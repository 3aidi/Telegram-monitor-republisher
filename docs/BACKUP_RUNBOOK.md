# Off-box backup runbook (Litestream + sessions)

Goal: if the AWS box dies, the database AND the Telegram session files
survive somewhere else, encrypted. Today backups sit on the same disk.

## 1. Create storage (your hand, ~5 minutes)
1. Create an S3 bucket (or any S3-compatible storage, e.g. Cloudflare R2 —
   free tier is plenty). Block all public access. Enable versioning.
2. Create an access key scoped to ONLY that bucket (read/write/list).
3. Keep the key pair out of git and chat; it goes only into
   /etc/litestream.yml on the box (chmod 600).

## 2. Install Litestream on the box
```bash
# Pick the latest release from https://github.com/benbjohnson/litestream/releases
curl -L https://github.com/benbjohnson/litestream/releases/download/v0.5.2/litestream-0.5.2-linux-amd64.tar.gz | tar xz
sudo install -m 0755 litestream /usr/local/bin/litestream
litestream version
```
(Check the releases page for the newest version and adjust the URL.)

## 3. Configure
```bash
sudo cp deploy/litestream.yml.example /etc/litestream.yml
sudo nano /etc/litestream.yml   # fill bucket/region/keys, fix db path
sudo chmod 600 /etc/litestream.yml
sudo cp deploy/litestream.service.example /etc/systemd/system/litestream.service
sudo systemctl daemon-reload
sudo systemctl enable --now litestream
systemctl status litestream
litestream snapshots -config /etc/litestream.yml /home/ubuntu/Telegram-monitor-republisher/monitor.db
```

## 4. Session files (equally critical)
Litestream only covers the database. The *.session files are full account
credentials — back them up ENCRYPTED, never plain:
```bash
# One-time: create an age keypair on your own machine, keep the private key offline.
# https://github.com/FiloSottile/age
tar czf - *.session | age -r age1YOUR_PUBLIC_KEY > sessions-backup.tar.gz.age
# Upload sessions-backup.tar.gz.age to the same bucket (aws s3 cp / rclone).
```
Re-run after adding/removing a forwarder account. Never upload raw .session files.

## 5. Restore test (do it once, then yearly)
```bash
litestream restore -config /etc/litestream.yml -o /tmp/restore-test.db \
  /home/ubuntu/Telegram-monitor-republisher/monitor.db
sqlite3 /tmp/restore-test.db "PRAGMA integrity_check; SELECT count(*) FROM listings;"
```
A backup that was never restored is a hope, not a backup.

## 6. Dead-man switch (healthchecks.io)
1. Create a free check at https://healthchecks.io (period 10 min, grace 5 min).
2. Put its ping URL in .env: HEALTHCHECK_PING_URL=https://hc-ping.com/<uuid>
   (optional HEALTHCHECK_INTERVAL_SECONDS=300)
3. Restart the bot; the check should turn green within one interval.
