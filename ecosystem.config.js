module.exports = {
  apps: [
    {
      name: "cinebox",
      script: "app.py",
      interpreter: "./venv/bin/python3",
      cwd: __dirname,
      watch: false,
      autorestart: true,
      max_restarts: 10,
      env: {
        FLASK_ENV: "production",
      },
      out_file: "./logs/out.log",
      error_file: "./logs/error.log",
      merge_logs: true,
      time: true,
    },
  ],
};
