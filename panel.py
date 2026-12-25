#!/usr/bin/env python3
"""
panel.py - Panel kontrol Telegram (tombol) + engine blast multi-akun dalam 1 proses.

Setup:
  1. Buat bot di @BotFather -> isi "bot_token" di panel.json
  2. Isi "admin_ids" (ID Telegram Anda, bisa lebih dari 1) -> tanya @userinfobot
  3. Jalankan: python3 panel.py   (atau lewat PM2, app "panel")

Fitur: pilih akun, pilih grup (tombol centang), atur pesan, delay & durasi,
MULAI/STOP, status, tambah akun (login dari chat), notifikasi & laporan harian.
"""

import asyncio
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta

from telethon import TelegramClient, Button, events
from telethon.helpers import add_surrogate, generate_random_long
from telethon.tl.functions.messages import EditMessageRequest, SendMessageRequest
from telethon.tl.types import MessageEntityBold, InputRichMessageHTML
from telethon.errors import (
    ApiIdInvalidError,
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)

from bot import (
    BASE_DIR, INSTANCES_DIR, SESSION_DIR, log, path_instance, terapkan_default,
    save_instance, resolve_groups, siapkan_pesan, loop_kirim, hitung_delay,
    kirim_tanpa_tunggu, parse_telegram_link, tipe_grup,
)

PANEL_FILE = os.path.join(BASE_DIR, 'panel.json')
ROTASI_FILE = os.path.join(BASE_DIR, 'rotasi.json')
MEDIA_DIR = os.path.join(BASE_DIR, 'media')
PER_HALAMAN = 20

# Config mode rotasi — sengaja dipisah dari panel.json supaya code tidak
# pernah menulis ulang file yang berisi bot_token.
# Format multi: {'grup': [GRUP_ROTASI_DEFAULT, ...]} — tiap grup rotasi
# punya akun, delay, durasi, dan engine sendiri (boleh jalan bersamaan).
GRUP_ROTASI_DEFAULT = {
    'nama': 'Rotasi 1',
    'akun': [],            # nama akun yang DICENTANG untuk ikut rotasi
    'delay_rotasi': 600,   # jeda antar giliran akun, dalam detik
    'durasi_jam': 0,       # 0 = selamanya
    'running': False,
    'mulai': None,         # unix time rotasi dimulai (buat hitung sisa durasi)
    'giliran': None,       # akun yang mendapat giliran BERIKUTNYA
    'flood_until': {},     # nama akun -> unix time selesai cooldown flood
}
ROTASI_DEFAULT = {'grup': []}

PANEL = {}
ADMIN_IDS = []
BOT = None
AKUN = {}   # nama -> {task, client, siklus, kirim, terakhir, hasil, next}
STATE = {}  # uid -> {akun, flow, tahap, nama, phone, client, grup_list, terpilih, halaman, info}
ROTASI_TASK = {}   # nama grup rotasi -> asyncio.Task


# ────────────────────────── util instance/akun ──────────────────────────

def daftar_akun():
    if not os.path.isdir(INSTANCES_DIR):
        return []
    return sorted(
        os.path.splitext(f)[0] for f in os.listdir(INSTANCES_DIR)
        if f.endswith('.json') and not f.startswith('_')
    )


def baca(nama):
    with open(path_instance(nama), 'r') as f:
        cfg = json.load(f)
    return terapkan_default(cfg, nama)


def entri_akun(nama):
    if nama not in AKUN:
        AKUN[nama] = {'task': None, 'client': None, 'siklus': 0,
                      'kirim': 0, 'terakhir': '-', 'hasil': '-', 'next': None}
    return AKUN[nama]


def berjalan(nama):
    t = AKUN.get(nama, {}).get('task')
    return t is not None and not t.done()


def st_uid(uid):
    if uid not in STATE:
        STATE[uid] = {'akun': daftar_akun()[0] if daftar_akun() else None}
    return STATE[uid]


def akun_aktif(uid):
    st = st_uid(uid)
    if not st.get('akun') or st['akun'] not in daftar_akun():
        daftar = daftar_akun()
        st['akun'] = daftar[0] if daftar else None
    return st.get('akun')


def ambil_info(uid):
    return st_uid(uid).pop('info', None)


def txt_delay(cfg):
    d = int(cfg.get('delay', 30))
    return f'{d} detik' if d < 60 else f'{d // 60} menit'


def txt_durasi(cfg):
    j = float(cfg.get('jam', 0) or 0)
    return 'selamanya' if j <= 0 else f'{j:g} jam'


def txt_preview(cfg):
    if cfg['mode'] == 'forward':
        return f'Forward: {cfg.get("forward_link") or "-"}'
    if cfg.get('pesan_dari_saved'):
        return 'Pesan dari Saved Messages (pesan terakhir akun ini)'
    isi = cfg.get('pesan') or ''
    if cfg.get('media'):
        isi = (isi + f'\n[media: {os.path.basename(cfg["media"])}]').strip()
    isi = isi or '(kosong)'
    return isi[:200] + ('...' if len(isi) > 200 else '')


def mode_label(cfg):
    if cfg['mode'] == 'forward':
        return '🔗 Forward link'
    return '📄 Saved Messages' if cfg.get('pesan_dari_saved') else '✍️ Teks manual'


# ────────────────────────── UI: teks rich + tombol berwarna ──────────────────────────

def _ui(teks):
    """Ubah marker ``**tebal**`` menjadi entity bold.

    Sisanya dikirim literal (parse_mode=None) supaya karakter markdown
    di nama grup / pesan user tidak salah dibaca parser Telegram.
    Offset entity memakai panjang UTF-16 (add_surrogate) agar tepat
    untuk teks yang mengandung emoji.
    """
    if not teks:
        return '', []
    plain, ents = [], []
    pos = 0
    idx = 0
    for m in re.finditer(r'\*\*(.+?)\*\*', teks, re.S):
        seg = teks[idx:m.start()]
        plain.append(seg)
        pos += len(add_surrogate(seg))
        tebal = m.group(1)
        plain.append(tebal)
        ents.append(MessageEntityBold(offset=pos, length=len(add_surrogate(tebal))))
        pos += len(add_surrogate(tebal))
        idx = m.end()
    plain.append(teks[idx:])
    return ''.join(plain), ents


def _rich(teks):
    """True kalau teks memakai HTML rich message (<table>/<b>)."""
    return '<table' in teks or '<b>' in teks


def _strip_rich(teks):
    """Fallback: buang tag HTML, sisakan teks polos."""
    return re.sub(r'</?(?:table|tr|th|td|b|i|u|s|code|pre|blockquote|a|br)\b[^>]*>',
                  '', teks)


def _esc(x):
    return html.escape(str(x), quote=False)


def _id_pesan(ev):
    """ID pesan yang dibawa event (message event / callback query)."""
    try:
        m = getattr(ev, 'message', None)
        if m is not None and getattr(m, 'id', None):
            return m.id
    except Exception:
        pass
    try:
        return ev.query.msg_id
    except Exception:
        return None


def _markup(ev, kw):
    b = kw.get('buttons')
    return BOT.build_reply_markup(b) if b else None


async def _kirim_rich(ev, teks, kw):
    """Kirim rich message (HTML) + reply markup, catat id kartu."""
    r = await BOT(SendMessageRequest(
        peer=await ev.get_input_chat(), message='',
        random_id=generate_random_long(),
        rich_message=InputRichMessageHTML(html=teks),
        reply_markup=_markup(ev, kw)))
    mid = getattr(r, 'id', None)
    if mid is None:
        for u in getattr(r, 'updates', None) or []:
            m = getattr(u, 'message', None)
            if m is not None and getattr(m, 'id', None):
                mid = m.id
                break
    try:
        uid = ev.sender_id
        if uid in ADMIN_IDS and mid:
            st_uid(uid)['kartu'] = mid
    except Exception:
        pass
    return r


async def _ubah_rich(ev, teks, kw):
    """Edit pesan jadi rich message (HTML) + reply markup."""
    mid = _id_pesan(ev)
    if not mid:
        mid = st_uid(ev.sender_id).get('kartu')
    await BOT(EditMessageRequest(
        peer=await ev.get_input_chat(), id=mid,
        rich_message=InputRichMessageHTML(html=teks),
        reply_markup=_markup(ev, kw)))
    return True


async def balas(ev, teks, **kw):
    """Kirim pesan. Pakai rich message kalau teks berisi <table>/<b>,
    selain itu teks biasa dengan bold marker ``**``.

    ID pesan terakhir dicatat ke STATE supaya kartu bisa dikelola
    (diganti/dihapus) tanpa menumpuk.
    """
    if _rich(teks):
        try:
            return await _kirim_rich(ev, teks, kw)
        except Exception as ex:
            log('WARN', f'Rich message gagal -> fallback biasa: {ex}')
            teks = _strip_rich(teks)
    t, e = _ui(teks)
    kw.setdefault('parse_mode', None)
    msg = await ev.respond(t, formatting_entities=e, **kw)
    try:
        uid = ev.sender_id
        if uid in ADMIN_IDS and getattr(msg, 'id', None):
            st_uid(uid)['kartu'] = msg.id
    except Exception:
        pass
    return msg


async def ubah(ev, teks, **kw):
    """Edit pesan (rich HTML kalau teks berisi <table>/<b>, else biasa)."""
    if _rich(teks):
        try:
            return await _ubah_rich(ev, teks, kw)
        except Exception as ex:
            log('WARN', f'Edit rich gagal -> fallback biasa: {ex}')
            teks = _strip_rich(teks)
    t, e = _ui(teks)
    kw.setdefault('parse_mode', None)
    return await ev.edit(t, formatting_entities=e, **kw)


async def tampilkan_menu(uid, ev=None):
    """Kartu root + reply keyboard.

    Kirim pesan baru supaya keyboard pasti muncul (edit tidak selalu
    menampilkan reply keyboard), lalu HAPUS kartu lama supaya tidak menumpuk.
    """
    teks, _ = layar_utama(uid)
    st = st_uid(uid)
    lama = st.get('kartu')
    if ev is None:
        return
    msg = await balas(ev, teks, buttons=kb_menu(uid))
    baru = st_uid(uid).get('kartu')
    if lama and baru and lama != baru:
        try:
            await BOT.delete_messages(uid, [lama])
        except Exception as ex:
            log('WARN', f'Gagal hapus kartu lama: {ex}')


async def ganti_kartu(uid, ev, teks, tomb):
    """Kirim kartu baru lalu hapus kartu lama.

    Edit tidak dipakai untuk ganti layar dari root karena kartu root
    membawa reply keyboard yang ditolak server saat diedit.
    Kalau hapus gagal, biarkan menumpuk (tidak mematikan).
    """
    lama = st_uid(uid).get('kartu')
    await balas(ev, teks, buttons=tomb)
    baru = st_uid(uid).get('kartu')
    if lama and baru and lama != baru:
        try:
            await BOT.delete_messages(uid, [lama])
        except Exception as ex:
            log('WARN', f'Gagal hapus kartu lama: {ex}')


async def notif(teks):
    t, e = _ui(teks)
    for uid in ADMIN_IDS:
        try:
            await BOT.send_message(uid, t, formatting_entities=e, parse_mode=None)
        except Exception as e2:
            log('WARN', f'Gagal notif ke {uid}: {e2}')


# ────────────────────────── client & engine ──────────────────────────

def path_session(cfg, nama):
    s = cfg.get('session', nama)
    if not os.path.isabs(s):
        s = os.path.join(SESSION_DIR, s)
    return s


async def dapatkan_client(nama):
    st = entri_akun(nama)
    c = st.get('client')
    if c and c.is_connected():
        return c
    cfg = baca(nama)
    s = path_session(cfg, nama)
    if not os.path.exists(s + '.session'):
        raise RuntimeError('Session belum ada. Login dulu via menu ➕ Tambah Akun.')
    c = TelegramClient(s, int(cfg['api_id']), str(cfg['api_hash']))
    await c.connect()
    if not await c.is_user_authorized():
        await c.disconnect()
        raise RuntimeError('Session tidak valid — hapus file session lalu login ulang via ➕ Tambah Akun.')
    st['client'] = c
    return c


async def mulai_blast(nama):
    if berjalan(nama):
        return False, f'{nama} sudah berjalan.'
    if rotasi_berjalan() and nama in akun_rotasi_aktif():
        return False, f'🔄 {nama} sedang digerakkan rotasi — keluarkan dulu di ⚙ Mode Rotasi.'
    cfg = baca(nama)
    if not cfg.get('grup'):
        return False, 'Grup belum dipilih.'
    client = await dapatkan_client(nama)
    groups = await resolve_groups(client, cfg['grup'])
    if not groups:
        return False, 'Tidak ada grup valid (cek menu Grup).'
    try:
        pesan, forward = await siapkan_pesan(client, cfg)
    except ValueError as e:
        return False, str(e)
    st = entri_akun(nama)
    st.update({'siklus': 0, 'kirim': 0, 'terakhir': '-', 'hasil': '-', 'next': None})
    cfg['running'] = True
    save_instance(nama, cfg)
    st['task'] = asyncio.create_task(jalankan_engine(nama, client, groups, pesan, cfg, forward))
    return True, f'🚀 Blast {nama} dimulai ({len(groups)} grup).'


def hentikan(nama):
    st = entri_akun(nama)
    t = st.get('task')
    if t and not t.done():
        t.cancel()
        try:
            cfg = baca(nama)
            cfg['running'] = False
            save_instance(nama, cfg)
        except Exception:
            pass
        return True
    return False


async def jalankan_engine(nama, client, groups, pesan, cfg, forward):
    st = entri_akun(nama)

    def on_cycle(siklus, ok, total):
        st['siklus'] = siklus
        st['kirim'] += ok
        st['terakhir'] = datetime.now().strftime('%H:%M')
        st['hasil'] = f'{ok}/{total}'
        try:
            st['next'] = datetime.now() + timedelta(seconds=hitung_delay(cfg))
        except Exception:
            st['next'] = None

    try:
        await loop_kirim(client, groups, pesan, cfg, forward, on_cycle=on_cycle)
        await notif(f'⏰ Blast {nama} selesai (sesuai durasi).')
    except asyncio.CancelledError:
        await notif(f'⏹ Blast {nama} dihentikan.')
    except Exception as e:
        log('ERROR', f'Engine {nama} error: {e}')
        await notif(f'⚠️ {nama} error: {e}')
    finally:
        st['task'] = None
        try:
            c = baca(nama)
            c['running'] = False
            save_instance(nama, c)
        except Exception:
            pass


async def resume_berjalan():
    # Rotasi dulu — semua grup yang sebelumnya menyala waktu restart
    for g in baca_rotasi()['grup']:
        if not g.get('running'):
            continue
        try:
            ok, msg = await mulai_rotasi(g.get('nama'), resume=True)
            await notif(msg if ok else f'⚠️ Resume rotasi "{g.get("nama")}" gagal: {msg}')
        except Exception as e:
            log('ERROR', f'Resume rotasi {g.get("nama")} gagal: {e}')
            await notif(f'⚠️ Resume rotasi gagal: {e}')

    # Akun yang sudah digerakkan rotasi tidak usah dijalankan terpisah
    ditangani_rotasi = akun_rotasi_aktif() if rotasi_berjalan() else []

    for nama in daftar_akun():
        if nama in ditangani_rotasi:
            continue
        try:
            if baca(nama).get('running'):
                ok, msg = await mulai_blast(nama)
                await notif(msg if ok else f'⚠️ Resume {nama} gagal: {msg}')
        except Exception as e:
            log('ERROR', f'Resume {nama} gagal: {e}')
            await notif(f'⚠️ Resume {nama} gagal: {e}')


# ────────────────────────── mode rotasi (giliran antar akun) ──────────────────────────

def _grup_normal(g, i):
    """Lengkapi field grup rotasi yang belum ada (default aman)."""
    g.setdefault('nama', f'Rotasi {i + 1}')
    g.setdefault('akun', [])
    g.setdefault('delay_rotasi', 600)
    g.setdefault('durasi_jam', 0)
    g.setdefault('running', False)
    g.setdefault('mulai', None)
    g.setdefault('giliran', None)
    if not isinstance(g.get('flood_until'), dict):
        g['flood_until'] = {}
    return g


def baca_rotasi():
    """Baca rotasi.json -> {'grup': [grup, ...]}.

    File boleh belum ada / rusak -> pakai default (tanpa grup).
    Format LAMA (rotasi tunggal datar) otomatis dimigrasikan jadi
    satu grup rotasi bernama 'Rotasi 1'.
    """
    cfg = {'grup': []}
    if os.path.exists(ROTASI_FILE):
        try:
            with open(ROTASI_FILE, 'r') as f:
                cfg = json.load(f)
        except Exception as e:
            log('WARN', f'rotasi.json tidak terbaca ({e}) -> pakai default')
    if not isinstance(cfg, dict):
        cfg = {'grup': []}
    if not isinstance(cfg.get('grup'), list):
        # ── format lama: satu rotasi datar -> migrasi ──
        lama = cfg
        g = {
            'nama': 'Rotasi 1',
            'akun': lama.get('akun_rotasi') or [],
            'delay_rotasi': lama.get('delay_rotasi', 600),
            'durasi_jam': lama.get('durasi_jam', 0),
            'running': lama.get('running', False),
            'mulai': lama.get('mulai'),
            'giliran': lama.get('giliran'),
            'flood_until': lama.get('flood_until') or {},
        }
        cfg = {'grup': [g]}
        try:
            simpan_rotasi(cfg)
            log('INFO', 'rotasi.json dimigrasikan ke format multi grup rotasi.')
        except Exception as e:
            log('WARN', f'Gagal simpan hasil migrasi rotasi.json: {e}')
    cfg['grup'] = [_grup_normal(g, i) for i, g in enumerate(cfg['grup'])
                   if isinstance(g, dict)]
    return cfg


def daftar_grup_rotasi():
    """Semua grup rotasi (list of dict)."""
    return baca_rotasi()['grup']


def cari_grup(nama):
    """Cari grup rotasi berdasarkan nama. None = tidak ada."""
    for g in baca_rotasi()['grup']:
        if g.get('nama') == nama:
            return g
    return None


def simpan_grup(grup, nama_lama=None):
    """Simpan 1 grup rotasi: ganti yang namanya cocok, kalau tidak ada -> tambah."""
    cfg = baca_rotasi()
    kunci = nama_lama or grup.get('nama')
    for i, g in enumerate(cfg['grup']):
        if g.get('nama') == kunci:
            cfg['grup'][i] = grup
            break
    else:
        cfg['grup'].append(grup)
    simpan_rotasi(cfg)


def grup_aktif(uid):
    """Grup rotasi yang sedang dibuka user (STATE['grup_rotasi'])."""
    nama = st_uid(uid).get('grup_rotasi')
    return cari_grup(nama) if nama else None


def akun_rotasi_aktif(grup=None):
    """Daftar akun yang ikut rotasi.

    - ``grup=None`` -> semua akun di SEMUA grup yang sedang berjalan
      (dipakai supaya akun tidak jalan dobel di mode biasa / grup lain).
    - ``grup`` dict -> daftar akun grup itu saja.

    Akun yang sudah dihapus dari panel otomatis dibuang dari daftar giliran.
    """
    if grup is None:
        semua = []
        for g in baca_rotasi()['grup']:
            if g.get('running'):
                semua += g.get('akun') or []
    else:
        semua = grup.get('akun') or []
    ada = set(daftar_akun())
    out = []
    for n in semua:
        if n in ada and n not in out:
            out.append(n)
    return out


def rotasi_berjalan(nama=None):
    """True kalau grup rotasi sedang berjalan.

    - ``nama`` str -> grup itu saja.
    - ``nama=None`` -> ada grup yang sedang berjalan.
    """
    if nama is not None:
        t = ROTASI_TASK.get(nama)
        return t is not None and not t.done()
    return any(not t.done() for t in ROTASI_TASK.values() if t is not None)


def simpan_rotasi(cfg):
    with open(ROTASI_FILE, 'w') as f:
        json.dump(cfg, f, indent=2)


def txt_detik(d):
    d = int(d or 0)
    if d < 60:
        return f'{d} detik'
    if d < 3600:
        return f'{d // 60} menit'
    return f'{d // 3600} jam'


def txt_jam(j):
    j = float(j or 0)
    return 'selamanya' if j <= 0 else f'{j:g} jam'


def sisa_durasi_rotasi(cfg):
    """Sisa waktu rotasi (detik). None = tanpa batas. <= 0 = sudah habis."""
    jam = float(cfg.get('durasi_jam', 0) or 0)
    if jam <= 0:
        return None
    mulai = cfg.get('mulai')
    if not mulai:
        return None
    return (float(mulai) + jam * 3600) - time.time()


def kandidat_layak(nama, cfg_rotasi):
    """Akun boleh dapat giliran kalau: config terbaca, grup terpilih,
    file session ada, dan sedang tidak cooldown flood."""
    try:
        cfg = baca(nama)
    except Exception:
        return False
    if not cfg.get('grup'):
        return False
    try:
        if not os.path.exists(path_session(cfg, nama) + '.session'):
            return False
    except Exception:
        return False
    until = float((cfg_rotasi.get('flood_until') or {}).get(nama, 0) or 0)
    return time.time() >= until


async def grup_rotasi(nama, client, cfg):
    """resolve_groups + cache, supaya get_dialogs() tidak dipanggil tiap giliran."""
    st = entri_akun(nama)
    kunci = tuple(cfg.get('grup') or [])
    if st.get('grup_kunci') == kunci and st.get('grup_cache') is not None:
        return st['grup_cache']
    groups = await resolve_groups(client, cfg['grup'])
    st['grup_kunci'] = kunci
    st['grup_cache'] = groups
    return groups


async def satu_giliran(nama, grup):
    """Kirim 1 siklus untuk akun ini — semua grup dikirim BERSAMAAN.

    Mengembalikan (flood_detik, terkirim, total_grup).
    """
    cfg = baca(nama)
    client = await dapatkan_client(nama)
    groups = await grup_rotasi(nama, client, cfg)
    if not groups:
        return 0, 0, 0
    pesan, forward = await siapkan_pesan(client, cfg)
    mode_forward = cfg['mode'] == 'forward'

    hasil = await asyncio.gather(
        *[kirim_tanpa_tunggu(client, g, pesan, forward, mode_forward) for g in groups]
    )
    flood = max([d for s, d in hasil if s == 'flood'], default=0)
    ok = sum(1 for s, _ in hasil if s == 'ok')

    st = entri_akun(nama)
    st['siklus'] = int(st.get('siklus', 0)) + 1
    st['kirim'] = int(st.get('kirim', 0)) + ok
    st['terakhir'] = datetime.now().strftime('%H:%M')
    st['hasil'] = f'{ok}/{len(hasil)}'
    st['next'] = datetime.now() + timedelta(seconds=int(grup.get('delay_rotasi', 600) or 0))
    return flood, ok, len(hasil)


async def jalankan_rotasi(nama_grup):
    """Engine rotasi 1 grup: akun1 -> tunggu delay -> akun2 -> ... -> balik.

    Tiap giliran = 1 siklus penuh (kirim ke SEMUA grup akun itu, paralel).
    Kalau kena FloodWait: akun langsung di-cooldown, giliran LANJUT ke akun
    berikutnya tanpa menunggu delay. Grup yang gagal otomatis terkirim ulang
    pada giliran berikutnya akun tersebut (karena tiap giliran selalu kirim
    ke semua grup).
    """
    flood_berturut = 0
    gagal = set()   # akun yang config-nya bermasalah (pesan kosong dkk)

    try:
        while True:
            grup = cari_grup(nama_grup)
            if grup is None or not grup.get('running'):
                log('INFO', f'Rotasi "{nama_grup}" dimatikan.')
                await notif(f'🔄 Rotasi "{nama_grup}" dimatikan.')
                break

            sisa = sisa_durasi_rotasi(grup)
            if sisa is not None and sisa <= 0:
                log('INFO', f'Durasi rotasi "{nama_grup}" habis.')
                await notif(f'⏰ Durasi rotasi "{nama_grup}" habis — blast dihentikan.')
                break

            akun = akun_rotasi_aktif(grup)
            if not akun:
                log('WARN', f'Rotasi "{nama_grup}" berhenti: tidak ada akun dipilih.')
                await notif(f'⚠️ Rotasi "{nama_grup}" berhenti: tidak ada akun dipilih.\n'
                            'Buka ⚙ Mode Rotasi → grup ini → 🔁 Akun Rotasi, lalu centang akunnya.')
                break

            # ── pilih akun berikutnya yang layak ──
            giliran = grup.get('giliran')
            idx = akun.index(giliran) if giliran in akun else 0
            nama = None
            for _ in range(len(akun)):
                kandidat = akun[idx]
                idx = (idx + 1) % len(akun)
                if kandidat not in gagal and kandidat_layak(kandidat, grup):
                    nama = kandidat
                    break

            if nama is None:
                if all(n in gagal for n in akun):
                    log('ERROR', f'Rotasi "{nama_grup}" berhenti: semua akun bermasalah.')
                    await notif(f'⚠️ Rotasi "{nama_grup}" berhenti: semua akun bermasalah (cek Grup & Pesan).')
                    break
                # semua akun sedang cooldown flood -> tunggu yang paling dekat
                now = time.time()
                cooldown = [float(v) - now for v in (grup.get('flood_until') or {}).values()
                            if float(v) > now]
                tunggu = int(min(cooldown)) + 1 if cooldown else 60
                log('INFO', f'[{nama_grup}] Tidak ada akun siap -> tunggu {tunggu}s')
                await asyncio.sleep(tunggu)
                continue

            # catat giliran berikutnya (urutan tetap & tersimpan saat restart)
            grup['giliran'] = akun[idx]
            simpan_grup(grup)

            # ── jalankan 1 giliran ──
            try:
                flood, ok, total = await satu_giliran(nama, grup)
            except asyncio.CancelledError:
                raise
            except ValueError as e:
                # pesan belum diisi / config tidak lengkap -> akun dilewati
                log('ERROR', f'{nama} tidak bisa jalan: {e}')
                await notif(f'⚠️ Rotasi {nama_grup} melewati {nama}: {e}')
                gagal.add(nama)
                continue
            except Exception as e:
                log('ERROR', f'Giliran {nama} gagal: {e}')
                await notif(f'⚠️ Rotasi {nama_grup}: {nama} gagal -> {e}')
                await asyncio.sleep(30)
                continue

            log('INFO', f'[{nama_grup}] Giliran {nama} selesai: {ok}/{total} terkirim'
                        + (f' | FLOOD {flood}s' if flood else ''))

            if flood:
                # kunci akun ini sampai floodwait habis, langsung pindah akun
                grup = cari_grup(nama_grup)
                if grup is None:
                    break
                grup.setdefault('flood_until', {})[nama] = time.time() + flood
                simpan_grup(grup)
                flood_berturut += 1
                if flood_berturut >= len(akun):
                    log('WARN', f'{flood_berturut} akun berturut-turut kena flood -> jeda 60 detik')
                    flood_berturut = 0
                    await asyncio.sleep(60)
                continue

            flood_berturut = 0
            delay = int(grup.get('delay_rotasi', 600) or 0)
            if delay > 0:
                log('INFO', f'[{nama_grup}] Tunggu {txt_detik(delay)} sebelum giliran berikutnya...')
                await asyncio.sleep(delay)

    except asyncio.CancelledError:
        await notif(f'⏹ Rotasi "{nama_grup}" dihentikan.')
    except Exception as e:
        log('ERROR', f'Engine rotasi "{nama_grup}" error: {e}')
        await notif(f'⚠️ Rotasi "{nama_grup}" error: {e}')
    finally:
        ROTASI_TASK.pop(nama_grup, None)
        try:
            g = cari_grup(nama_grup)
            if g:
                g['running'] = False
                simpan_grup(g)
        except Exception:
            pass


async def mulai_rotasi(nama_grup, resume=False):
    if rotasi_berjalan(nama_grup):
        return False, f'Rotasi "{nama_grup}" sudah berjalan.'
    grup = cari_grup(nama_grup)
    if not grup:
        return False, 'Grup rotasi tidak ditemukan.'
    akun = daftar_akun()
    if not akun:
        return False, 'Belum ada akun.'

    terpilih = akun_rotasi_aktif(grup)
    if not terpilih:
        return False, ('Belum ada akun dipilih untuk rotasi.\n'
                       'Buka ⚙ Mode Rotasi → grup ini → 🔁 Akun Rotasi, lalu centang akunnya.')

    # akun terpilih tidak boleh sedang jalan mode biasa (biar tidak dobel kirim)
    sibuk = [n for n in terpilih if berjalan(n)]
    if sibuk:
        return False, f'{", ".join(sibuk)} sedang jalan mode biasa — STOP dulu.'

    # akun juga tidak boleh dipakai grup rotasi LAIN yang sedang berjalan
    dipakai = set(akun_rotasi_aktif())   # semua akun di grup berjalan
    bentrok = [n for n in terpilih if n in dipakai]
    if bentrok:
        return False, (f'{", ".join(bentrok)} sudah dipakai grup rotasi lain '
                       'yang sedang berjalan — hentikan dulu grup itu.')

    layak = [n for n in terpilih if kandidat_layak(n, grup)]
    if not layak:
        return False, 'Akun terpilih tidak ada yang siap (cek menu Grup & session).'

    # pastikan pesan tiap akun valid, supaya tidak error di tengah jalan
    for n in layak:
        try:
            c = await dapatkan_client(n)
            await siapkan_pesan(c, baca(n))
        except Exception as e:
            return False, f'{n} tidak siap: {e}'

    grup['running'] = True
    if grup.get('giliran') not in terpilih:
        grup['giliran'] = terpilih[0]
    if not resume or not grup.get('mulai'):
        grup['mulai'] = time.time()
    simpan_grup(grup)

    ROTASI_TASK[nama_grup] = asyncio.create_task(jalankan_rotasi(nama_grup))
    return True, (f'🔄 Rotasi "{nama_grup}" dimulai ({len(terpilih)} akun: '
                  f'{", ".join(terpilih)}, jeda {txt_detik(grup["delay_rotasi"])}).')


def hentikan_rotasi(nama_grup):
    ok = False
    t = ROTASI_TASK.get(nama_grup)
    if t and not t.done():
        t.cancel()
        ok = True
    try:
        g = cari_grup(nama_grup)
        if g and g.get('running'):
            g['running'] = False
            simpan_grup(g)
            ok = True
    except Exception:
        pass
    return ok


async def proses_modedelay(uid, ev, text, st):
    angka = re.sub(r'[^0-9]', '', text or '')
    if not angka:
        await balas(ev, '❌ Masukkan angka MENIT (contoh: 45):')
        return
    grup = grup_aktif(uid)
    if not grup:
        st['flow'] = None
        await balas(ev, '❌ Grup rotasi tidak ditemukan.')
        return
    grup['delay_rotasi'] = int(angka) * 60
    simpan_grup(grup)
    st.update({'flow': None, 'info': f'Delay rotasi: {angka} menit'})
    teks, tomb = layar_mode(uid)
    await balas(ev, '✅ Delay rotasi disimpan.', buttons=tomb)
    await balas(ev, teks, buttons=tomb)


async def proses_tambah_grup(uid, ev, text, st):
    """Simpan nama grup rotasi baru, lalu buka layar detailnya."""
    nama = (text or '').strip()
    if not nama or len(nama) > 40 or ':' in nama:
        await balas(ev, '❌ Nama tidak valid (1-40 karakter, tanpa tanda ":"):')
        return
    for g in daftar_grup_rotasi():
        if (g.get('nama') or '').lower() == nama.lower():
            st['flow'] = None
            teks, tomb = layar_mode_rotasi(uid)
            await balas(ev, f'❌ Grup rotasi "{nama}" sudah ada.', buttons=tomb)
            await balas(ev, teks, buttons=tomb)
            return
    g = dict(GRUP_ROTASI_DEFAULT)
    g['nama'] = nama
    simpan_grup(g)
    st.update({'flow': None, 'grup_rotasi': nama,
               'info': f'Grup rotasi "{nama}" dibuat.'})
    teks, tomb = layar_mode(uid)
    await balas(ev, teks, buttons=tomb)


# ────────────────────────── layar / tombol ──────────────────────────

# Menu utama pakai reply keyboard (di bawah kolom input, tanpa warna).
# Tap tombol reply keyboard mengirim teks -> dipetakan ke aksi callback lama.
PETA_MENU = {
    '👤 Akun': 'akun:list',
    '📢 Grup': 'grup:open',
    '📝 Pesan': 'pesan:open',
    '⏱ Delay & Durasi': 'delay:open',
    '📊 Status': 'status',
    '⚙️ Mode Rotasi': 'grow:daftar',
    '➕ Tambah Akun': 'tambah:mulai',
    '▶ MULAI': 'main:open',
    '⏹ STOP': 'main:stop',
}


def kb_menu(uid):
    """Keyboard balasan menu utama (tombol di bawah kolom input)."""
    nama = akun_aktif(uid)
    aksi = '⏹ STOP' if (nama and berjalan(nama)) else '▶ MULAI'
    # single_use: keyboard hilang otomatis setelah 1 tombol ditekan (masuk opsi)
    t = lambda s: Button.text(s, resize=True, single_use=True)
    return [
        [t('👤 Akun'), t('📢 Grup')],
        [t('📝 Pesan'), t('⏱ Delay & Durasi')],
        [t('📊 Status'), t('⚙️ Mode Rotasi')],
        [t(aksi), t('➕ Tambah Akun')],
    ]


def layar_utama(uid):
    """Menu utama (rich table). Tombol dikirim via reply keyboard, jadi tomb=None."""
    nama = akun_aktif(uid)
    if not nama:
        return ('<b>🎛 PANEL KONTROL BLAST</b>\n'
                'Belum ada akun. Tap <b>➕ Tambah Akun</b> untuk login akun pertama.',
                None)
    info = ambil_info(uid)
    jalan = berjalan(nama)
    roto = rotasi_berjalan()
    ikut_rotasi = roto and nama in akun_rotasi_aktif()
    if jalan:
        status = '🟢 Berjalan (mode biasa)'
    elif ikut_rotasi:
        status = '🔄 Digerakkan rotasi'
    else:
        status = '⏸ Berhenti'
    teks = ('<b>🎛 PANEL KONTROL BLAST</b>\n'
            '<table bordered striped compact>\n'
            f'<tr><th>Akun aktif</th><td>{_esc(nama)}</td></tr>\n'
            f'<tr><th>Status</th><td>{status}</td></tr>')
    for g in baca_rotasi()['grup']:
        if rotasi_berjalan(g.get('nama')):
            teks += (f'\n<tr><th>Giliran {_esc(g.get("nama"))}</th>'
                     f'<td>{_esc(g.get("giliran") or "-")}</td></tr>')
    teks += '\n</table>'
    if info:
        teks += f'\n<i>{_esc(info)}</i>'
    teks += '\n👇 Pakai tombol di bawah kolom pesan.'
    return teks, None


def layar_akun(uid):
    daftar = daftar_akun()
    if not daftar:
        return ('👤 **PILIH AKUN**\n'
                '────────────────\n\n'
                'Belum ada akun. Tap **➕ Tambah Akun**.',
                [[Button.inline('➕ Tambah Akun', b'tambah:mulai')],
                 [Button.inline('◀ Kembali', b'utama')]])
    teks = ('👤 **PILIH AKUN**\n'
            '────────────────\n'
            '🟢 = sedang berjalan\n')
    tomb = [[Button.inline(f'{"🟢" if berjalan(n) else "⚪️"} {n}', f'akun:pilih:{n}'.encode())]
            for n in daftar]
    tomb.append([Button.inline('◀ Kembali', b'utama')])
    return teks, tomb


def layar_grup(uid):
    st = st_uid(uid)
    nama = st.get('akun')
    lst = st.get('grup_list', [])
    sel = st.get('terpilih', set())
    total_hal = max(1, (len(lst) + PER_HALAMAN - 1) // PER_HALAMAN)
    hal = st['halaman'] = min(st.get('halaman', 0), total_hal - 1)
    info = ambil_info(uid)
    teks = (f'📢 **GRUP — {nama}**\n'
            f'────────────────\n'
            f'✔ Terpilih: **{len(sel)}** / {len(lst)}\n'
            'Centang grup tujuan, lalu **💾 Simpan**.')
    if info:
        teks += f'\nℹ️ {info}'
    tomb = []
    halaman = lst[hal * PER_HALAMAN:(hal + 1) * PER_HALAMAN]
    for i in range(0, len(halaman), 2):
        baris = []
        for gid, gnama, _tipe in halaman[i:i + 2]:
            dipilih = gid in sel
            label = ('✔ ' if dipilih else '▫️ ') + (gnama or '(tanpa nama)')[:16]
            baris.append(Button.inline(label, f'grup:tgl:{gid}'.encode()))
        tomb.append(baris)
    if total_hal > 1:
        nav = []
        if hal > 0:
            nav.append(Button.inline('◀', b'grup:nav:-1'))
        nav.append(Button.inline(f'{hal + 1}/{total_hal}', b'grup:nav:0'))
        if hal < total_hal - 1:
            nav.append(Button.inline('▶', b'grup:nav:1'))
        tomb.append(nav)
    tomb.append([Button.inline('✅ Pilih Semua', b'grup:semua'),
                 Button.inline('⬜ Kosongkan', b'grup:kosong')])
    tomb.append([Button.inline(f'💾 Simpan ({len(sel)})', b'grup:simpan'),
                 Button.inline('⟳ Muat Ulang', b'grup:muat')])
    tomb.append([Button.inline('◀ Kembali', b'utama')])
    return teks, tomb


def layar_pesan(uid):
    nama = akun_aktif(uid)
    cfg = baca(nama)
    info = ambil_info(uid)
    teks = (f'📝 **PESAN — {nama}**\n'
            f'────────────────\n'
            f'Mode: **{mode_label(cfg)}**\n\n'
            f'Isi:\n{txt_preview(cfg)}')
    if cfg.get('footer'):
        teks += f'\n\n📎 Footer: {cfg["footer"]}'
    if info:
        teks += f'\nℹ️ {info}'
    tanda = lambda aktif: '✔ ' if aktif else '▫️ '
    aktif_saved = cfg['mode'] != 'forward' and cfg.get('pesan_dari_saved')
    aktif_manual = cfg['mode'] != 'forward' and not cfg.get('pesan_dari_saved')
    aktif_fwd = cfg['mode'] == 'forward'
    tomb = [[
        Button.inline(tanda(aktif_saved) + 'Saved Messages', b'pesan:mode:saved'),
        Button.inline(tanda(aktif_manual) + 'Teks manual', b'pesan:mode:manual'),
    ], [
        Button.inline(tanda(aktif_fwd) + 'Forward link', b'pesan:mode:forward'),
    ]]
    if cfg['mode'] == 'forward':
        tomb.append([Button.inline('🔗 Ganti Link', b'pesan:link')])
    else:
        tomb.append([Button.inline('📝 Ganti Pesan', b'pesan:ganti'),
                     Button.inline('⌨ Footer', b'pesan:footer')])
    tomb.append([Button.inline('◀ Kembali', b'utama')])
    return teks, tomb


def layar_delay(uid):
    nama = akun_aktif(uid)
    cfg = baca(nama)
    info = ambil_info(uid)
    teks = (f'⏱ **DELAY & DURASI — {nama}**\n'
            f'────────────────\n'
            f'⏳ Delay antar siklus: **{txt_delay(cfg)}**\n'
            f'⌛ Durasi: **{txt_durasi(cfg)}**')
    if cfg.get('delay_random'):
        teks += f'\n🎲 Delay acak {cfg["delay_random"]} menit (di-set via JSON)'
    if info:
        teks += f'\nℹ️ {info}'
    tomb = [
        [Button.inline('30 mnt', b'delay:set:30'),
         Button.inline('45 mnt', b'delay:set:45'),
         Button.inline('60 mnt', b'delay:set:60')],
        [Button.inline('⌨ Custom (menit)', b'delay:custom')],
        [Button.inline('∞ Selamanya', b'durasi:set:0'),
         Button.inline('24 jam', b'durasi:set:24'),
         Button.inline('30 hari', b'durasi:set:720')],
        [Button.inline('◀ Kembali', b'utama')],
    ]
    return teks, tomb


def layar_konfirmasi(uid):
    nama = akun_aktif(uid)
    cfg = baca(nama)
    n_grup = len(cfg.get('grup', []))
    teks = (f'🚀 **MULAI BLAST — {nama}**\n'
            f'────────────────\n'
            f'👥 Grup   : **{n_grup}** grup\n'
            f'⏱ Delay   : {txt_delay(cfg)}\n'
            f'⌛ Durasi  : {txt_durasi(cfg)}\n'
            f'💬 Pesan   : {txt_preview(cfg)}')
    return (teks, [[Button.inline('✅ Ya, Mulai', b'main:ya'),
                    Button.inline('❌ Batal', b'main:batal')]])


def layar_status(uid):
    info = ambil_info(uid)
    jalan = [g for g in baca_rotasi()['grup'] if rotasi_berjalan(g.get('nama'))]
    rot = akun_rotasi_aktif() if jalan else []
    # nama grup -> grup, buat cek giliran & cooldown per grup
    per_grup = {g.get('nama'): g for g in jalan}
    grup_akun = {}   # akun -> nama grup rotasi yang memakainya
    for g in jalan:
        for n in akun_rotasi_aktif(g):
            grup_akun.setdefault(n, g.get('nama'))

    teks = '<b>📊 STATUS</b>'
    for g in jalan:
        daftar_g = akun_rotasi_aktif(g)
        teks += ('\n<i>🔁 Rotasi ' + _esc(
            f'{g.get("nama")}: {len(daftar_g)} akun '
            f'({", ".join(daftar_g) or "-"}) | '
            f'Giliran {g.get("giliran") or "-"} | '
            f'{txt_detik(g.get("delay_rotasi"))} | '
            f'Durasi {txt_jam(g.get("durasi_jam"))}') + '</i>')
    if info:
        teks += f'\n<i>{_esc(info)}</i>'
    teks += ('\n<table bordered striped compact>'
             '\n<tr><th>Akun</th><th>Mode</th><th>Siklus</th><th>Terkirim</th></tr>')
    catatan = []
    for nama in daftar_akun():
        st = AKUN.get(nama) or {}
        if berjalan(nama):
            mode = '🟢 biasa'
        elif nama in grup_akun:
            g = per_grup.get(grup_akun[nama]) or {}
            mode = ('▶ rotasi' if nama == g.get('giliran') else '⏸ rotasi')
        else:
            mode = '⏸ berhenti'
        teks += (f'\n<tr><td>{_esc(nama)}</td><td>{mode}</td>'
                 f'<td>{st.get("siklus", 0)}</td><td>{st.get("kirim", 0)}</td></tr>')
        if berjalan(nama) and st.get('next'):
            catatan.append(f'⏭ {nama} ~ {st["next"].strftime("%H:%M")}')
        if nama in grup_akun:
            g = per_grup.get(grup_akun[nama]) or {}
            until = float((g.get('flood_until') or {}).get(nama, 0) or 0)
            if until > time.time():
                catatan.append(f'🧊 {nama} flood {int(until - time.time())}s')
    teks += '\n</table>'
    if catatan:
        teks += '\n' + _esc(' • '.join(catatan))
    return (teks, [[Button.inline('◀ Kembali', b'utama')]])


def layar_mode_rotasi(uid):
    """Daftar grup rotasi (kartu MODE ROTASI dari menu root)."""
    info = ambil_info(uid)
    grup = daftar_grup_rotasi()

    teks = ('<b>⚙️ MODE ROTASI</b>\n'
            '<i>Lorem ipsum dolor sit amet, consectetur adipiscing elit, '
            'sed do eiusmod tempor incididunt ut labore et dolore magna '
            'aliqua. Ut enim ad minim veniam, quis nostrud exercitation '
            'ullamco laboris.</i>')
    if grup:
        teks += ('\n<table bordered striped compact>'
                 '\n<tr><th>Grup Rotasi</th><th>Status</th><th>Akun</th>'
                 '<th>Jeda</th></tr>')
        for g in grup:
            jalan = rotasi_berjalan(g.get('nama'))
            teks += (f'\n<tr><td>{_esc(g.get("nama"))}</td>'
                     f'<td>{"🟢 berjalan" if jalan else "⏸ berhenti"}</td>'
                     f'<td>{len(akun_rotasi_aktif(g))}</td>'
                     f'<td>{_esc(txt_detik(g.get("delay_rotasi")))}</td></tr>')
        teks += '\n</table>'
    else:
        teks += ('\n<table bordered striped compact>'
                 '\n<tr><th>Grup Rotasi</th></tr>'
                 '\n<tr><td>Belum ada — tap tombol di bawah.</td></tr>'
                 '\n</table>')
    if info:
        teks += f'\n<i>{_esc(info)}</i>'

    tomb = []
    for g in grup:
        tanda = '🟢' if rotasi_berjalan(g.get('nama')) else '▫️'
        tomb.append([Button.inline(
            f'{tanda} {g.get("nama")}', f'grow:open:{g.get("nama")}'.encode())])
    tomb.append([Button.inline('➕ Tambah Grup Rotasi', b'grow:tambah')])
    tomb.append([Button.inline('◀ Menu Utama', b'utama')])
    return teks, tomb


def layar_mode(uid):
    """Detail 1 grup rotasi (dibuka dari daftar Mode Rotasi)."""
    cfg_r = grup_aktif(uid)
    if not cfg_r:
        return layar_mode_rotasi(uid)
    info = ambil_info(uid)
    akun = daftar_akun()
    jalan = rotasi_berjalan(cfg_r.get('nama'))
    terpilih = akun_rotasi_aktif(cfg_r)
    mode_biasa = [n for n in akun if berjalan(n)]

    if jalan:
        mode_txt = '🔄 Rotasi — BERJALAN'
    elif mode_biasa:
        mode_txt = '⚡ Mode biasa berjalan'
    else:
        mode_txt = '⏸ Berhenti'

    teks = (f'<b>⚙️ MODE — {_esc(cfg_r.get("nama"))}</b>\n'
            '<table bordered striped compact>\n'
            f'<tr><th>Mode</th><td>{_esc(mode_txt)}</td></tr>\n'
            f'<tr><th>Akun rotasi</th><td>{len(terpilih)} / {len(akun)} dipilih</td></tr>')
    if terpilih:
        teks += f'\n<tr><th></th><td>{_esc(", ".join(terpilih))}</td></tr>'
    if mode_biasa:
        teks += f'\n<tr><th>Mode biasa</th><td>{_esc(", ".join(mode_biasa))}</td></tr>'
    teks += (f'\n<tr><th>Delay rotasi</th><td>{_esc(txt_detik(cfg_r.get("delay_rotasi")))}</td></tr>'
             f'\n<tr><th>Durasi</th><td>{_esc(txt_jam(cfg_r.get("durasi_jam")))}</td></tr>')
    if jalan:
        teks += f'\n<tr><th>Giliran</th><td>{_esc(cfg_r.get("giliran") or "-")}</td></tr>'
        now = time.time()
        cooling = [f'{n} ({int(float(v) - now)}s)'
                   for n, v in (cfg_r.get('flood_until') or {}).items()
                   if float(v) > now]
        if cooling:
            teks += f'\n<tr><th>Cooldown</th><td>{_esc(", ".join(cooling))}</td></tr>'
    teks += '\n</table>'
    if info:
        teks += f'\n<i>{_esc(info)}</i>'

    tomb = []
    if jalan:
        tomb.append([Button.inline('⏹ Hentikan Rotasi', b'mode:stop')])
    else:
        tomb.append([Button.inline(f'🔄 Mulai Rotasi ({len(terpilih)})', b'mode:start')])
    tomb.append([Button.inline(f'🔁 Akun Rotasi ({len(terpilih)})', b'mode:akun')])
    tomb.append([
        Button.inline('30 mnt', b'mode:set:30'),
        Button.inline('45 mnt', b'mode:set:45'),
        Button.inline('60 mnt', b'mode:set:60'),
    ])
    tomb.append([Button.inline('⌨ Custom Delay (menit)', b'mode:custom')])
    tomb.append([
        Button.inline('∞ Selamanya', b'mode:durasi:0'),
        Button.inline('24 jam', b'mode:durasi:24'),
        Button.inline('30 hari', b'mode:durasi:720'),
    ])
    tomb.append([Button.inline('🗑 Hapus Grup', b'mode:hapus')])
    tomb.append([Button.inline('◀ Kembali', b'grow:daftar')])
    return teks, tomb


def layar_akun_rotasi(uid):
    """Checkbox pemilihan akun yang ikut rotasi. Simpan langsung saat di-tap."""
    daftar = daftar_akun()
    cfg_r = grup_aktif(uid)
    if not cfg_r:
        return layar_mode_rotasi(uid)
    dipilih = akun_rotasi_aktif(cfg_r)
    info = ambil_info(uid)

    if not daftar:
        return ('🔁 **AKUN ROTASI**\n'
                '────────────────\n\n'
                'Belum ada akun. Tap **➕ Tambah Akun** untuk login akun pertama.',
                [[Button.inline('➕ Tambah Akun', b'tambah:mulai')],
                 [Button.inline('◀ Kembali', b'mode:open')]])

    teks = (f'🔁 **AKUN ROTASI** — {cfg_r.get("nama")}\n'
            f'────────────────\n'
            f'✔ Terpilih: **{len(dipilih)}** / {len(daftar)}\n'
            'Akun tanpa centang tetap bisa dipakai\n'
            'di mode biasa (**▶ MULAI**).')
    if rotasi_berjalan(cfg_r.get('nama')):
        teks += '\n\n⚠️ Rotasi berjalan — perubahan\nberlaku di giliran berikutnya.'
    if info:
        teks += f'\nℹ️ {info}'

    tomb = []
    for i in range(0, len(daftar), 2):
        baris = []
        for n in daftar[i:i + 2]:
            pilih = n in dipilih
            label = ('✔ ' if pilih else '▫️ ') + n[:16]
            baris.append(Button.inline(label, f'mode:tgl:{n}'.encode()))
        tomb.append(baris)
    tomb.append([Button.inline('✅ Pilih Semua', b'mode:semua'),
                 Button.inline('⬜ Kosongkan', b'mode:kosong')])
    tomb.append([Button.inline(f'💾 Selesai ({len(dipilih)})', b'mode:open')])
    return teks, tomb


def terkunci(nama):
    """Kunci pengaturan akun ini.

    Terkunci kalau: (a) akun punya task blast sendiri, atau (b) rotasi sedang
    jalan DAN akun ini termasuk yang dicentang. Akun di LUAR rotasi tetap
    bisa diedit & di-▶ MULAI selama rotasi berjalan.
    """
    if berjalan(nama):
        return True
    return rotasi_berjalan() and nama in akun_rotasi_aktif()


# ────────────────────────── tambah akun (login dari chat) ──────────────────────────

def validasi_nama_akun(nama):
    """Kembalikan pesan error, atau None kalau nama valid.

    Nama dipakai sebagai nama file (instances/<nama>.json dan sessions/<nama>.session)
    sekaligus ditampilkan di pesan panel, jadi karakternya dibatasi.
    """
    if not nama:
        return 'Nama kosong.'
    if len(nama) > 30:
        return 'Nama terlalu panjang — maksimal 30 karakter.'
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9\-(). ]*', nama):
        return ('Nama hanya boleh huruf, angka, spasi, titik, strip, dan kurung.\n'
                'Harus diawali huruf/angka dan tanpa karakter khusus (_, *, #, dsb).')
    if nama.lower() in {a.lower() for a in daftar_akun()}:
        return f'Nama "{nama}" sudah dipakai akun lain.'
    if os.path.exists(os.path.join(SESSION_DIR, nama + '.session')):
        return f'Nama "{nama}" masih punya file session lama — pilih nama lain.'
    return None


async def proses_login(uid, ev, text, st):
    tahap = st.get('tahap')

    if tahap == 'nama':
        nama = re.sub(r'\s+', ' ', text).strip()
        salah = validasi_nama_akun(nama)
        if salah:
            await balas(ev, f'❌ {salah}\n\nKetik ulang nama akun:')
            return
        st['nama'] = nama
        st['tahap'] = 'phone'
        await balas(ev, 
            f'✅ Nama "{nama}" dipakai.\n\n'
            'Ketik nomor HP akun Telegram baru\n'
            '(format +628xxxx, kode dikirim ke akun itu):')
        return

    if tahap == 'phone':
        phone = text.strip()
        if not phone.startswith('+'):
            await balas(ev, '❌ Format nomor harus diawali + (contoh: +62812xxxx).\nKetik ulang nomornya:')
            return
        phone = re.sub(r'[^0-9+]', '', phone)
        try:
            client = TelegramClient(os.path.join(SESSION_DIR, st['nama']),
                                    int(PANEL['api_id']), str(PANEL['api_hash']))
            await client.connect()
            await client.send_code_request(phone)
            st['client'] = client
            st['phone'] = phone
            st['tahap'] = 'code'
            await balas(ev, '📨 Kode verifikasi sudah dikirim ke akun Telegram tersebut.\nKetik kodenya:')
        except PhoneNumberInvalidError:
            await balas(ev, '❌ Nomor tidak valid. Ketik ulang:')
        except FloodWaitError as e:
            await balas(ev, f'⏳ Telegram minta tunggu {e.seconds} detik. Ketik nomor lagi nanti.')
        except ApiIdInvalidError:
            await balas(ev, '❌ api_id/api_hash di panel.json salah.')
        except Exception as e:
            await balas(ev, f'❌ Gagal: {e}')
    elif tahap == 'code':
        try:
            await st['client'].sign_in(phone=st['phone'], code=text.strip())
            await selesaikan_login(uid, ev, st)
        except SessionPasswordNeededError:
            st['tahap'] = 'password'
            await balas(ev, '🔐 Akun ini pakai 2FA. Ketik password-nya:')
        except PhoneCodeInvalidError:
            await balas(ev, '❌ Kode salah. Ketik ulang:')
        except Exception as e:
            await balas(ev, f'❌ Gagal: {e}')
    elif tahap == 'password':
        try:
            await st['client'].sign_in(password=text)
            await selesaikan_login(uid, ev, st)
        except PasswordHashInvalidError:
            await balas(ev, '❌ Password salah. Ketik ulang:')
        except Exception as e:
            await balas(ev, f'❌ Gagal: {e}')


async def selesaikan_login(uid, ev, st):
    nama = st['nama']
    try:
        await st['client'].disconnect()
    except Exception:
        pass
    cfg = terapkan_default({
        'api_id': PANEL['api_id'], 'api_hash': PANEL['api_hash'],
        'delay': 30, 'jam': 0, 'grup': [], 'running': False,
        'telepon': st.get('phone', ''),
    }, nama)
    save_instance(nama, cfg)
    entri_akun(nama)
    st.update({'flow': None, 'tahap': None, 'client': None, 'akun': nama})
    await balas(ev, 
        f'✅ Akun {nama} berhasil ditambahkan!',
        buttons=[[Button.inline(f'📥 Pilih Grup {nama}', b'grup:open')],
                 [Button.inline('◀ Menu Utama', b'utama')]],
    )


# ────────────────────────── input teks (flow) ──────────────────────────

async def proses_input(uid, ev, text):
    st = st_uid(uid)
    flow = st.get('flow')

    if flow == 'login':
        await proses_login(uid, ev, text, st)
        return

    if flow == 'modedelay':
        await proses_modedelay(uid, ev, text, st)
        return

    if flow == 'growtambah':
        await proses_tambah_grup(uid, ev, text, st)
        return

    nama = akun_aktif(uid)
    if not nama:
        st['flow'] = None
        await balas(ev, '❌ Tidak ada akun aktif.')
        return
    if terkunci(nama):
        st['flow'] = None
        await balas(ev, f'⛔ {nama} sedang berjalan — STOP dulu untuk ubah pengaturan.')
        return

    if flow == 'pesan':
        cfg = baca(nama)
        media_path = None
        if ev.message.media:
            try:
                media_path = await BOT.download_media(ev.message, file=MEDIA_DIR)
            except Exception as e:
                await balas(ev, f'⚠️ Gagal simpan media: {e}')
        if not text and not media_path:
            await balas(ev, '❌ Kosong. Kirim teks atau foto/video sebagai pesan blast:')
            return
        if text:
            cfg['pesan'] = text
        if media_path:
            cfg['media'] = media_path
        cfg['pesan_dari_saved'] = False
        cfg['mode'] = 'teks'
        save_instance(nama, cfg)
        st['flow'] = None
        teks, tomb = layar_pesan(uid)
        await balas(ev, '✅ Pesan disimpan.', buttons=tomb)
        await balas(ev, teks, buttons=tomb)
        return

    if flow == 'link':
        peer, mid = parse_telegram_link(text)
        if peer is None:
            await balas(ev, '❌ Link tidak valid. Contoh: https://t.me/namachannel/123')
            return
        cfg = baca(nama)
        cfg['forward_link'] = text
        cfg['mode'] = 'forward'
        save_instance(nama, cfg)
        st['flow'] = None
        teks, tomb = layar_pesan(uid)
        await balas(ev, '✅ Link forward disimpan.', buttons=tomb)
        await balas(ev, teks, buttons=tomb)
        return

    if flow == 'footer':
        cfg = baca(nama)
        cfg['footer'] = '' if text == '-' else text
        save_instance(nama, cfg)
        st['flow'] = None
        teks, tomb = layar_pesan(uid)
        await balas(ev, '✅ Footer disimpan.' if text != '-' else '✅ Footer dihapus.', buttons=tomb)
        await balas(ev, teks, buttons=tomb)
        return

    if flow == 'delay':
        angka = re.sub(r'[^0-9]', '', text)
        if not angka or not 1 <= int(angka) <= 10080:
            await balas(ev, '❌ Masukkan angka menit (1–10080):')
            return
        cfg = baca(nama)
        cfg['delay'] = int(angka) * 60
        cfg.pop('delay_random', None)
        save_instance(nama, cfg)
        st['flow'] = None
        teks, tomb = layar_delay(uid)
        await balas(ev, f'✅ Delay: {angka} menit.', buttons=tomb)
        await balas(ev, teks, buttons=tomb)
        return

    st['flow'] = None


# ────────────────────────── handler tombol ──────────────────────────

async def tangani_klik(uid, data):
    st = st_uid(uid)
    parts = data.split(':')
    cmd = parts[0]
    nama = akun_aktif(uid)

    if cmd == 'utama':
        st['flow'] = None
        return layar_utama(uid)

    if cmd == 'status':
        return layar_status(uid)

    # ── akun ──
    if cmd == 'akun' and parts[1] == 'list':
        return layar_akun(uid)
    if cmd == 'akun' and parts[1] == 'pilih':
        st['akun'] = parts[2]
        st['info'] = f'Akun aktif: {parts[2]}'
        return layar_utama(uid)

    # ── grup ──
    if cmd == 'grup':
        if parts[1] == 'open':
            if not nama:
                return ('Belum ada akun.', [[Button.inline('➕ Tambah Akun', b'tambah:mulai')]])
            if terkunci(nama):
                st['info'] = f'⛔ {nama} sedang berjalan — STOP dulu.'
                return layar_utama(uid)
            try:
                client = await dapatkan_client(nama)
                dialogs = await client.get_dialogs()
            except Exception as e:
                return (f'❌ {e}', [[Button.inline('◀ Kembali', b'utama')]])
            grup = [(d.entity.id, d.name or '(tanpa nama)', tipe_grup(d.entity))
                    for d in dialogs if d.is_group]
            if not grup:
                return ('❌ Tidak ada grup di akun ini.',
                        [[Button.inline('◀ Kembali', b'utama')]])
            st.update({'flow': None, 'grup_list': grup,
                       'terpilih': set(baca(nama).get('grup', [])), 'halaman': 0})
            return layar_grup(uid)
        if parts[1] == 'tgl':
            gid = int(parts[2])
            sel = st.setdefault('terpilih', set())
            if gid in sel:
                sel.discard(gid)
            else:
                sel.add(gid)
            return layar_grup(uid)
        if parts[1] == 'semua':
            lst = st.get('grup_list', [])
            st['terpilih'] = {gid for gid, _n, _t in lst}
            st['info'] = f'✅ Semua grup dipilih ({len(st["terpilih"])})'
            return layar_grup(uid)
        if parts[1] == 'kosong':
            st['terpilih'] = set()
            st['info'] = '⬜ Pilihan dikosongkan'
            return layar_grup(uid)
        if parts[1] == 'nav':
            if parts[2] != '0':
                st['halaman'] = max(0, st.get('halaman', 0) + int(parts[2]))
            return layar_grup(uid)
        if parts[1] == 'simpan':
            sel = st.get('terpilih', set())
            cfg = baca(nama)
            cfg['grup'] = sorted(sel)
            save_instance(nama, cfg)
            st['info'] = f'✅ {len(sel)} grup tersimpan'
            return layar_grup(uid)
        if parts[1] == 'muat':
            return await tangani_klik(uid, 'grup:open')

    # ── pesan ──
    if cmd == 'pesan':
        if parts[1] == 'open':
            if not nama:
                return ('Belum ada akun.', [[Button.inline('➕ Tambah Akun', b'tambah:mulai')]])
            if terkunci(nama):
                st['info'] = f'⛔ {nama} sedang berjalan — STOP dulu.'
                return layar_utama(uid)
            return layar_pesan(uid)
        if parts[1] == 'mode':
            if terkunci(nama):
                st['info'] = f'⛔ {nama} sedang berjalan — STOP dulu.'
                return layar_utama(uid)
            mode = parts[2]
            cfg = baca(nama)
            if mode == 'saved':
                cfg['mode'] = 'teks'
                cfg['pesan_dari_saved'] = True
            elif mode == 'manual':
                cfg['mode'] = 'teks'
                cfg['pesan_dari_saved'] = False
            else:
                cfg['mode'] = 'forward'
            save_instance(nama, cfg)
            return layar_pesan(uid)
        if parts[1] == 'ganti':
            st['flow'] = 'pesan'
            return ('Kirim pesan blast SEKARANG (teks, foto, atau video) ke chat ini:',
                    [[Button.inline('❌ Batal', b'pesan:open')]])
        if parts[1] == 'link':
            st['flow'] = 'link'
            return ('Kirim link pesan yang akan di-forward:\nContoh: https://t.me/namachannel/123',
                    [[Button.inline('❌ Batal', b'pesan:open')]])
        if parts[1] == 'footer':
            st['flow'] = 'footer'
            return ('Kirim footer (teks tambahan setelah pesan).\nKirim "-" untuk menghapus footer:',
                    [[Button.inline('❌ Batal', b'pesan:open')]])

    # ── delay & durasi ──
    if cmd == 'delay':
        if parts[1] == 'open':
            if not nama:
                return ('Belum ada akun.', [[Button.inline('➕ Tambah Akun', b'tambah:mulai')]])
            if terkunci(nama):
                st['info'] = f'⛔ {nama} sedang berjalan — STOP dulu.'
                return layar_utama(uid)
            return layar_delay(uid)
        if parts[1] == 'set':
            if terkunci(nama):
                st['info'] = f'⛔ {nama} sedang berjalan — STOP dulu.'
                return layar_utama(uid)
            cfg = baca(nama)
            cfg['delay'] = int(parts[2]) * 60
            cfg.pop('delay_random', None)
            save_instance(nama, cfg)
            st['info'] = f'Delay: {parts[2]} menit'
            return layar_delay(uid)
        if parts[1] == 'custom':
            st['flow'] = 'delay'
            return ('Kirim delay dalam MENIT (contoh: 45):',
                    [[Button.inline('❌ Batal', b'delay:open')]])
    if cmd == 'durasi' and parts[1] == 'set':
        if terkunci(nama):
            st['info'] = f'⛔ {nama} sedang berjalan — STOP dulu.'
            return layar_utama(uid)
        cfg = baca(nama)
        cfg['jam'] = int(parts[2])
        save_instance(nama, cfg)
        st['info'] = 'Durasi: ' + ('selamanya' if int(parts[2]) == 0 else f'{parts[2]} jam')
        return layar_delay(uid)

    # ── mulai / stop ──
    if cmd == 'main':
        if parts[1] == 'open':
            if rotasi_berjalan() and nama in akun_rotasi_aktif():
                st['info'] = (f'🔄 {nama} sedang digerakkan rotasi.\n'
                              'Keluarkan dulu di ⚙ Mode Rotasi.')
                return layar_utama(uid)
            if not nama:
                return ('Belum ada akun.', [[Button.inline('➕ Tambah Akun', b'tambah:mulai')]])
            cfg = baca(nama)
            if not cfg.get('grup'):
                st['info'] = 'Grup belum dipilih — pilih dulu via ▸ Grup.'
                return layar_utama(uid)
            return layar_konfirmasi(uid)
        if parts[1] == 'ya':
            try:
                ok, msg = await mulai_blast(nama)
            except Exception as e:
                ok, msg = False, str(e)
            st['info'] = msg
            return layar_utama(uid)
        if parts[1] == 'stop':
            if berjalan(nama):
                hentikan(nama)
                st['info'] = '⏹ Menghentikan...'
            elif rotasi_berjalan() and nama in akun_rotasi_aktif():
                st['info'] = f'🔄 {nama} digerakkan rotasi —\nhentikan rotasi di ⚙ Mode Rotasi.'
            else:
                st['info'] = f'{nama} tidak sedang berjalan.'
            return layar_utama(uid)
        if parts[1] == 'batal':
            st['info'] = 'Dibatalkan.'
            return layar_utama(uid)

    # ── mode rotasi (daftar multi grup) ──
    if cmd == 'grow':
        if parts[1] == 'daftar':
            st['flow'] = None   # sekalian membatalkan input custom delay
            st.pop('grup_rotasi', None)
            return layar_mode_rotasi(uid)
        if parts[1] == 'tambah':
            st['flow'] = 'growtambah'
            return ('<b>➕ TAMBAH GRUP ROTASI</b>\n\n'
                    'Masukkan <b>NAMA</b> grup rotasi\n'
                    '(contoh: <b>Promo Akun A</b>):',
                    [[Button.inline('❌ Batal', b'grow:daftar')]])
        if parts[1] == 'open':
            nama_g = ':'.join(parts[2:])
            if not cari_grup(nama_g):
                st['info'] = f'Grup rotasi "{nama_g}" tidak ditemukan.'
                return layar_mode_rotasi(uid)
            st['grup_rotasi'] = nama_g
            st['flow'] = None
            return layar_mode(uid)

    # ── mode (detail grup rotasi) ──
    if cmd == 'mode':
        grup = grup_aktif(uid)
        if not grup:
            return layar_mode_rotasi(uid)
        if parts[1] == 'open':
            st['flow'] = None   # sekalian membatalkan input custom delay
            return layar_mode(uid)
        if parts[1] == 'akun':
            st['flow'] = None
            return layar_akun_rotasi(uid)
        if parts[1] == 'tgl':
            n = parts[2]
            pilih = akun_rotasi_aktif(grup)   # sekalian bersihkan nama yg sudah dihapus
            if n in pilih:
                pilih.remove(n)
                st['info'] = f'✖ {n} dikeluarkan dari rotasi'
            else:
                pilih.append(n)
                st['info'] = f'✔ {n} ikut rotasi'
            grup['akun'] = pilih
            simpan_grup(grup)
            return layar_akun_rotasi(uid)
        if parts[1] == 'semua':
            grup['akun'] = daftar_akun()
            simpan_grup(grup)
            st['info'] = f'Semua akun dipilih ({len(daftar_akun())})'
            return layar_akun_rotasi(uid)
        if parts[1] == 'kosong':
            grup['akun'] = []
            simpan_grup(grup)
            st['info'] = 'Centang dikosongkan'
            return layar_akun_rotasi(uid)
        if parts[1] == 'start':
            try:
                ok, msg = await mulai_rotasi(grup.get('nama'))
            except Exception as e:
                ok, msg = False, str(e)
            st['info'] = msg
            return layar_mode(uid)
        if parts[1] == 'stop':
            st['info'] = ('⏹ Rotasi dihentikan.'
                          if hentikan_rotasi(grup.get('nama'))
                          else 'Rotasi tidak berjalan.')
            return layar_mode(uid)
        if parts[1] == 'set':
            grup['delay_rotasi'] = int(parts[2]) * 60
            simpan_grup(grup)
            st['info'] = f'Delay rotasi: {parts[2]} menit'
            return layar_mode(uid)
        if parts[1] == 'custom':
            st['flow'] = 'modedelay'
            return ('Kirim delay antar GILIRAN akun dalam MENIT (contoh: 45):',
                    [[Button.inline('❌ Batal', b'mode:open')]])
        if parts[1] == 'durasi':
            grup['durasi_jam'] = int(parts[2])
            grup['mulai'] = time.time() if int(parts[2]) else None
            simpan_grup(grup)
            st['info'] = 'Durasi rotasi: ' + ('selamanya' if int(parts[2]) == 0 else f'{parts[2]} jam')
            return layar_mode(uid)
        if parts[1] == 'hapus':
            if len(parts) > 2 and parts[2] == 'ya':
                hentikan_rotasi(grup.get('nama'))   # pastikan engine mati dulu
                cfg = baca_rotasi()
                cfg['grup'] = [g for g in cfg['grup']
                               if g.get('nama') != grup.get('nama')]
                simpan_rotasi(cfg)
                st.pop('grup_rotasi', None)
                st['info'] = f'🗑 Grup rotasi "{grup.get("nama")}" dihapus.'
                return layar_mode_rotasi(uid)
            return (f'<b>🗑 HAPUS GRUP ROTASI</b>\n\n'
                    f'Grup: <b>{_esc(grup.get("nama"))}</b>\n'
                    f'Akun & pengaturannya ikut hilang.\n'
                    f'Lanjutkan?',
                    [[Button.inline('🗑 Ya, Hapus', b'mode:hapus:ya')],
                     [Button.inline('❌ Batal', b'mode:open')]])

    # ── tambah akun ──
    if cmd == 'tambah':
        if parts[1] == 'mulai':
            st.update({'flow': 'login', 'tahap': 'nama', 'nama': None,
                       'client': None, 'phone': None})
            return ('➕ TAMBAH AKUN\n\n'
                    'Ketik NAMA untuk akun baru\n'
                    '(contoh: jualan, akun kedua, marketing)\n'
                    'Nama ini hanya untuk mengenali akun di panel.\n'
                    'Boleh huruf, angka, spasi, titik, strip, kurung.',
                    [[Button.inline('❌ Batal', b'tambah:batal')]])
        if parts[1] == 'batal':
            if st.get('client'):
                try:
                    await st['client'].disconnect()
                except Exception:
                    pass
            st.update({'flow': None, 'tahap': None, 'client': None,
                       'nama': None, 'phone': None})
            return layar_utama(uid)

    return layar_utama(uid)


async def on_klik(ev):
    uid = ev.sender_id
    if uid not in ADMIN_IDS:
        try:
            await ev.answer('⛔ Anda bukan admin.', alert=True)
        except Exception:
            pass
        return
    try:
        hasil = await tangani_klik(uid, ev.data.decode())
    except Exception as e:
        log('ERROR', f'Klik {ev.data!r} error: {e}')
        hasil = (f'⚠️ Error: {e}', [[Button.inline('◀ Menu Utama', b'utama')]])
    try:
        await ev.answer()
    except Exception:
        pass
    if hasil:
        teks, tomb = hasil
        if tomb is None:
            # menu utama: edit kartu terakhir + tampilkan reply keyboard
            try:
                await tampilkan_menu(uid, ev)
            except Exception:
                pass
            return
        try:
            await ubah(ev, teks, buttons=tomb)
        except Exception:
            try:
                await ev.delete()
            except Exception:
                pass
            try:
                await balas(ev, teks, buttons=tomb)
            except Exception:
                pass


async def on_pesan(ev):
    if ev.out:
        return
    uid = ev.sender_id
    if uid not in ADMIN_IDS:
        if ev.is_private:
            try:
                await balas(ev, '⛔ Anda bukan admin panel ini.')
            except Exception:
                pass
        return
    text = (ev.raw_text or '').strip()
    if text in ('/start', '/menu'):
        kartu = st_uid(uid).get('kartu')   # kartu lama tetap diingat -> bisa dihapus
        STATE[uid] = {'akun': akun_aktif(uid), 'kartu': kartu}
        await tampilkan_menu(uid, ev)
        return
    if text in PETA_MENU:
        # tombol reply keyboard menu utama diklik -> ganti kartu (edit / kirim+hapus)
        hasil = await tangani_klik(uid, PETA_MENU[text])
        if hasil:
            teks, tomb = hasil
            if tomb is None:
                await tampilkan_menu(uid, ev)
            else:
                await ganti_kartu(uid, ev, teks, tomb)
        return
    st = st_uid(uid)
    if not st.get('flow'):
        return
    await proses_input(uid, ev, text)


# ────────────────────────── laporan harian ──────────────────────────

async def laporan_harian():
    while True:
        now = datetime.now()
        target = now.replace(hour=8, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        baris = ['📈 LAPORAN HARIAN']
        for nama in daftar_akun():
            st = AKUN.get(nama) or {}
            baris.append(f'{nama}: {st.get("kirim", 0)} pesan ({st.get("siklus", 0)} siklus terakhir)')
            st['kirim'] = 0
        try:
            await notif('\n'.join(baris))
        except Exception as e:
            log('WARN', f'Laporan harian gagal: {e}')


# ────────────────────────── main ──────────────────────────

def muat_config_panel():
    if not os.path.exists(PANEL_FILE):
        print('ERROR: file panel.json tidak ditemukan. Buat dulu (lihat contoh di repo).')
        sys.exit(1)
    with open(PANEL_FILE, 'r') as f:
        cfg = json.load(f)
    token = str(cfg.get('bot_token', '')).strip()
    if not token or 'GANTI' in token:
        print('ERROR: isi "bot_token" di panel.json (dapatkan dari @BotFather).')
        sys.exit(1)
    ids = cfg.get('admin_ids') or []
    if not ids:
        print('ERROR: isi "admin_ids" di panel.json (ID Telegram Anda — tanya @userinfobot).')
        sys.exit(1)
    if not cfg.get('api_id') or not cfg.get('api_hash'):
        print('ERROR: isi "api_id" & "api_hash" di panel.json (dari https://my.telegram.org).')
        sys.exit(1)
    cfg['bot_token'] = token
    cfg['admin_ids'] = [int(x) for x in ids]
    return cfg


async def main():
    global PANEL, ADMIN_IDS, BOT
    PANEL = muat_config_panel()
    ADMIN_IDS = PANEL['admin_ids']
    os.makedirs(MEDIA_DIR, exist_ok=True)
    os.makedirs(INSTANCES_DIR, exist_ok=True)
    os.makedirs(SESSION_DIR, exist_ok=True)

    for nama in daftar_akun():
        entri_akun(nama)

    BOT = TelegramClient(os.path.join(SESSION_DIR, 'panel_bot'),
                         int(PANEL['api_id']), str(PANEL['api_hash']))
    await BOT.start(bot_token=PANEL['bot_token'])
    BOT.add_event_handler(on_klik, events.CallbackQuery())
    BOT.add_event_handler(on_pesan, events.NewMessage(incoming=True))

    me = await BOT.get_me()
    log('INFO', f'Panel aktif sebagai @{me.username or me.id} | admin: {ADMIN_IDS}')
    log('INFO', f'Akun terdeteksi: {daftar_akun() or "(belum ada)"}')

    await notif('🎛 Panel kontrol aktif.')
    await resume_berjalan()
    asyncio.create_task(laporan_harian())

    await BOT.run_until_disconnected()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log('INFO', 'Panel dihentikan (Ctrl+C).')
