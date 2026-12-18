# Movie Magic — Movie Ticket Booking System

Flask application with the existing theatre directory, movie catalogue, showtime management, live seat availability, 2D/3D seat selection, booking history, admin tools, poster/photo uploads, password reset, and booking notifications.

## Storage modes

- **SQLite (local development):** `STORAGE_BACKEND=sqlite`. Uses the included `moviemagic.db` and the local SQLite adapter.
- **Amazon DynamoDB (EC2 production):** `STORAGE_BACKEND=dynamodb`. Uses the EC2 instance profile; do not put AWS access keys in `.env`. DynamoDB tables are created with on-demand billing and the existing four table names/partition keys.

The booking workflow uses a DynamoDB transaction to reserve seats and create a booking atomically. Seat selections are also saved in the browser for the current showtime and restored after a refresh; the live availability check removes seats that another customer has booked.

## Run locally on Windows

From this folder in PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
python -c "import secrets; print(secrets.token_hex(32))"
```

Put the generated value into `FLASK_SECRET_KEY` in `.env`. Keep `STORAGE_BACKEND=sqlite`, `FLASK_DEBUG=true`, and `SESSION_COOKIE_SECURE=false` for local HTTP. Then:

```powershell
.\.venv\Scripts\python.exe app.py
```

Open `http://127.0.0.1:5000`. Preserve `moviemagic.db`; it contains the starter users, 12 movies, 637 showtimes, and theatre media references. Do not run `seed-data` unless you intentionally want to add new sample showtimes.

## EC2 Ubuntu deployment (DynamoDB + SNS)

These steps assume Ubuntu on EC2 and that the instance role is attached. Replace `/home/ubuntu/MovieMagic` only if you choose another deployment directory.

### 1. Prepare AWS resources

1. Choose one AWS Region and use it consistently. The supplied configuration defaults to `ap-south-1` (Mumbai).
2. Create an SNS **Standard** topic named `MovieMagic-Booking-Confirmations` in that Region.
3. Create/attach an EC2 IAM instance profile with the policy in `iam-policy.json`. Replace `ACCOUNT_ID` with your AWS account ID before creating the policy. Keep the policy restricted to these four tables and the one SNS topic.
4. For initial table creation, temporarily add `dynamodb:ListTables` and `dynamodb:CreateTable` on `Resource: "*"` to the role or create the four tables in the AWS Console with the partition keys below. Remove those temporary setup permissions afterward.

| Table | Partition key | Type |
|---|---|---|
| MovieMagic_Users | email | String |
| MovieMagic_Movies | movie_id | String |
| MovieMagic_Shows | show_id | String |
| MovieMagic_Bookings | booking_id | String |

Use **On-demand / PAY_PER_REQUEST** capacity. No secondary indexes are required by the current application.

### 2. Upload and install on EC2

Upload the clean deployment ZIP to the instance, then run:

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip nginx unzip
sudo mkdir -p /home/ubuntu/MovieMagic
sudo chown ubuntu:www-data /home/ubuntu/MovieMagic
unzip MovieMagic_EC2_Ready.zip -d /tmp/moviemagic-release
cp -a /tmp/moviemagic-release/MOVIE_HOST/. /home/ubuntu/MovieMagic/
cd /home/ubuntu/MovieMagic
python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
```

Edit `.env` and set:

```ini
FLASK_SECRET_KEY=PASTE_A_NEW_RANDOM_SECRET_OF_AT_LEAST_32_CHARACTERS
STORAGE_BACKEND=dynamodb
AWS_REGION=ap-south-1
SNS_TOPIC_ARN=arn:aws:sns:ap-south-1:YOUR_ACCOUNT_ID:MovieMagic-Booking-Confirmations
FLASK_DEBUG=false
SESSION_COOKIE_SECURE=false
```

Generate the secret on EC2 with `python3 -c 'import secrets; print(secrets.token_hex(32))'`. Do not copy your development `.env` or AWS credentials to the server. `SESSION_COOKIE_SECURE=false` is only for initial HTTP testing by public IP; set it to `true` after HTTPS is configured.

### 3. Create tables and migrate the included starter data

```bash
cd /home/ubuntu/MovieMagic
./venv/bin/flask --app app init-db
./venv/bin/python scripts/migrate_sqlite_to_dynamodb.py --sqlite moviemagic.db --region ap-south-1
```

Migration is non-destructive: existing DynamoDB records are skipped rather than overwritten. The included database has 2 user records, 12 movies, 637 showtimes, and currently no bookings. Review the counts printed by the migration before going live. After migration, remove the temporary table-creation IAM permissions; the app runtime needs only the actions listed in the supplied policy.

### 4. Configure Gunicorn and Nginx

```bash
sudo cp /home/ubuntu/MovieMagic/moviemagic.service /etc/systemd/system/moviemagic.service
sudo cp /home/ubuntu/MovieMagic/nginx-moviemagic.conf /etc/nginx/sites-available/moviemagic
sudo ln -sfn /etc/nginx/sites-available/moviemagic /etc/nginx/sites-enabled/moviemagic
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl daemon-reload
sudo systemctl enable --now moviemagic
sudo systemctl enable --now nginx
```

Check the service:

```bash
sudo systemctl status moviemagic --no-pager
curl -i http://127.0.0.1:8000/health
curl -i http://127.0.0.1/health
sudo journalctl -u moviemagic -n 100 --no-pager
```

The EC2 security group should allow inbound TCP 80 (and 443 after HTTPS). Restrict TCP 22 SSH to your own IP. Do not expose port 8000 publicly.

### 5. Admin account

The included SQLite database contains an existing administrator record, but the migration carries that user into DynamoDB. If you need to create a new admin, run:

```bash
./venv/bin/flask --app app create-admin
```

Use a strong unique password. Do not run `seed-data` unless you intentionally want to add the sample catalogue/showtimes again.

### 6. SNS email delivery

In the application, a user can request an email subscription from the account/profile UI. SNS sends a confirmation email; the recipient must click **Confirm subscription**. Booking notifications are published to the topic with a per-user filter attribute. SNS acceptance does not guarantee inbox delivery. Set `SNS_TOPIC_ARN` correctly and verify a test subscription before relying on alerts.

### 7. HTTPS before public launch

For a real domain, point its DNS A record to the EC2 Elastic IP, install a TLS certificate (for example with Certbot for Nginx), configure the HTTPS server block, and then set `SESSION_COOKIE_SECURE=true` in `.env` followed by `sudo systemctl restart moviemagic`. Do not treat plain HTTP as a final production setup.

## Important operational notes

- Keep `.env`, private keys, and AWS credentials out of ZIPs, source control, and screenshots. The deployment ZIP deliberately excludes `.env` and `.venv`.
- The EC2 instance profile is the only AWS credential source expected by the app.
- Keep an EBS-backed persistent volume and regular backups. DynamoDB is the source of truth for users, movies, showtimes, and bookings in production; theatre photo metadata still uses the local `moviemagic.db` media table, so keep that file and the uploaded `static/uploads/` directory on persistent EBS storage or migrate media to object storage before using replaceable/ephemeral instances.
- Booking and seat updates are atomic. Notification failure is logged and does not roll back a successful booking.
- Run the smoke tests in the release notes after every deployment. Do not delete the supplied SQLite file until you have verified migration and backups.
