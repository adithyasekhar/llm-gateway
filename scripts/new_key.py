"""Create an API key for a team: prints the key (give it to the team) and its hash (put it in the config)."""
import hashlib
import secrets

key = "sk-gw-" + secrets.token_urlsafe(24)
print("key:        ", key)
print("key_sha256: ", hashlib.sha256(key.encode()).hexdigest())
