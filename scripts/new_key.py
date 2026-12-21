"""Create an API key for a team. The key is printed once (give it to the team); only its SHA-256 is stored.

    python scripts/new_key.py                                   # print a key and its hash for config/gateway.yaml
    python scripts/new_key.py --team research --secret-arn ARN  # also add the hash to the deployed keys secret
    python scripts/new_key.py --team research --secret-arn ARN --revoke HASH

The deployed gateway re-reads the secret every 5 minutes, so a new or revoked key takes effect without a redeploy.
"""
import argparse
import hashlib
import json
import secrets


def update_secret(arn: str, team: str, add: str | None, revoke: str | None, region: str | None) -> list[str]:
    import boto3

    sm = boto3.client("secretsmanager", region_name=region)
    doc = json.loads(sm.get_secret_value(SecretId=arn)["SecretString"] or "{}")
    hashes = [h for h in doc.get(team, []) if h != revoke]
    if add:
        hashes.append(add)
    doc[team] = hashes
    sm.put_secret_value(SecretId=arn, SecretString=json.dumps(doc))
    return hashes


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--team", help="team name, as in the config's teams: section")
    ap.add_argument("--secret-arn", help="keys secret ARN (terraform output keys_secret_arn)")
    ap.add_argument("--revoke", metavar="SHA256", help="remove this key hash instead of creating a key")
    ap.add_argument("--region")
    args = ap.parse_args()
    if args.secret_arn and not args.team:
        ap.error("--secret-arn needs --team")

    key = None if args.revoke else "sk-gw-" + secrets.token_urlsafe(24)
    digest = hashlib.sha256(key.encode()).hexdigest() if key else None
    if key:
        print("key:        ", key, "  <- shown once; store it in the team's secret manager")
        print("key_sha256: ", digest)
    if args.secret_arn:
        left = update_secret(args.secret_arn, args.team, digest, args.revoke, args.region)
        print(f"secret updated: team {args.team!r} now has {len(left)} key(s)")


if __name__ == "__main__":
    main()
