"""Print `export` lines that point the isolated environment's workers at a local combat-ai-core backend.

    eval "$(python3 -I scripts/backend_env.py ../combat-ai-core/.env)"

Used by scripts/isolated.sh in backend mode. Reads the backend's .env (its LiveKit key and secret, encryption key,
Redis, S3 bucket and credentials, port) and maps them to what the workers in deploy/isolated/compose.yml need. The
backend's Redis and MinIO are reached by container name on its compose network. Values are never printed elsewhere.
"""

from __future__ import annotations

import shlex
import sys
from urllib.parse import quote


def main(path: str) -> None:
    env: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    key = env.get("PROVIDER_CONFIG_SECRET_KEY") or env.get("COMMON_ENCRYPTION_KEY")
    need = {
        "PROVIDER_CONFIG_SECRET_KEY or COMMON_ENCRYPTION_KEY": key,
        "LIVEKIT_API_SECRET": env.get("LIVEKIT_API_SECRET"),
        "S3_ACCESS_KEY_ID": env.get("S3_ACCESS_KEY_ID"),
        "S3_SECRET_ACCESS_KEY": env.get("S3_SECRET_ACCESS_KEY"),
    }
    missing = [name for name, value in need.items() if not value]
    if missing:
        sys.exit(f"backend .env lacks: {', '.join(missing)}")
    if env.get("LIVEKIT_API_KEY", "devkey") != "devkey":
        sys.exit(
            "backend LIVEKIT_API_KEY must be devkey (deploy/isolated/livekit-backend.yaml signs webhooks with it)"
        )
    password = env.get("REDIS_PASSWORD", "")
    auth = f":{quote(password, safe='')}@" if password else ""
    out = {
        "LIVEKIT_API_KEY": "devkey",
        "LIVEKIT_API_SECRET": env["LIVEKIT_API_SECRET"],
        "COMMON_ENCRYPTION_KEY": key or "",
        "SUT_REDIS_URL": f"redis://{auth}combat-ai-core-redis-1:6379/{env.get('REDIS_DB') or '0'}",
        "SUT_BACKEND_URL": "http://host.docker.internal:" + env.get("PORT", "3002"),
        "SUT_S3_BUCKET": env.get("VOICE_AUDIO_STORAGE_BUCKET", "dev-bucket"),
        "SUT_S3_ENDPOINT": "http://combat-ai-core-minio-1:9000",
        "SUT_S3_KEY": env["S3_ACCESS_KEY_ID"],
        "SUT_S3_SECRET": env["S3_SECRET_ACCESS_KEY"],
        "SUT_S3_REGION": env.get("S3_REGION") or "us-east-1",
    }
    for k, v in out.items():
        print(f"export {k}={shlex.quote(v)}")


if __name__ == "__main__":
    main(sys.argv[1])
