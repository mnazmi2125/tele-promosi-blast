module.exports = {
  apps: [
    {
      name: 'broadcast-tele',
      script: 'panel.py',
      interpreter: 'python3',
      cwd: '/root/tele-promosi-blast',
      autorestart: true,
      restart_delay: 15000,
      max_restarts: 50,
      time: true
    }
  ]
};
