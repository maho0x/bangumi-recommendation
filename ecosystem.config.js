module.exports = {
    apps: [
        {
            name: "bangumi-recommendation",
            script: "./recommendation_server.py",
            interpreter: "/mnt1/docker/bangumi_search/venv/bin/python",
            cwd: "/mnt1/docker/bangumi_recommendation",
            autorestart: true,
            watch: false,
            env: {
                "PYTHONUNBUFFERED": "1",
                "DB_HOST": "127.0.0.1",
                "DB_PORT": "5432",
                "API_PORT": "12791",
            }
        }
    ]
};
