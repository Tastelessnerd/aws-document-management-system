# DocVault: secure document management on AWS

DocVault is a multi-user web app for storing, organising and retrieving personal documents. It is built with **Python/Flask** and deployed on **Amazon EC2**.

- Files go to **Amazon S3**, encrypted with a customer-managed **AWS KMS** key.
- User accounts, folders, document metadata and an audit log live in **Amazon RDS for PostgreSQL**.
- The server reaches AWS only through a least-privilege **IAM** role, so no access keys are stored anywhere.

![Dashboard](docs/screenshots/02-dashboard.png)

## Features

- **Accounts:** register, log in and log out. Passwords are hashed with scrypt, sessions are fixed on login, and login attempts are rate-limited.
- **Upload:** files up to 25 MB, with a per-user storage quota. The app checks the file type by extension *and* by its magic bytes, and records a SHA-256 checksum.
- **Download and preview:** short-lived (60 s) S3 presigned URLs, issued only after an ownership check.
- **Organise:** nested folders, rename, move, tags and descriptions.
- **Search:** by name, tag or description, filtered by file type, folder and upload date.
- **Delete:** removes the S3 object and its database row together.
- **Activity log:** uploads, downloads, edits, deletions, sign-ins and failed sign-ins, each with an IP address.

## Architecture

```mermaid
flowchart LR
    U([User's browser]) -->|HTTP / HTTPS| N
    subgraph AWS["AWS region (ap-south-1)"]
        subgraph VPC["VPC"]
            subgraph EC2["EC2 · Amazon Linux 2023 · docvault-web-sg"]
                N[Nginx reverse proxy] --> G[Gunicorn + Flask app]
            end
            R[("RDS PostgreSQL<br/>users · folders · documents · audit_logs<br/>docvault-db-sg: 5432 from web-sg only")]
        end
        S[("S3 bucket (private, versioned)<br/>users/&lt;id&gt;/&lt;uuid&gt;.ext")]
        K{{"KMS customer-managed key"}}
        I["IAM role (instance profile)"]
    end
    G -->|TLS, verify-full| R
    G -->|PutObject / DeleteObject with SSE-KMS| S
    S <-->|GenerateDataKey / Decrypt| K
    I -.->|temporary credentials| G
    U -.->|presigned GET, expires in 60 s| S
```

**Upload flow:**

1. The browser sends the file to Flask.
2. Flask validates the type, size, quota and magic bytes, and computes SHA-256.
3. Flask calls `PutObject` with `SSE-KMS` (S3 asks KMS for a data key).
4. Flask saves the metadata row in RDS. If that fails, the S3 object is deleted so the two stores never drift apart.

**Download flow:**

1. The browser asks Flask for the document.
2. Flask checks that the logged-in user owns it.
3. Flask signs a 60-second S3 URL and redirects the browser to it.
4. S3 decrypts the file with KMS and streams it straight to the browser. The bytes never pass through EC2.

## How each AWS service is used

| Service | What it does here | Security choices |
|---|---|---|
| **EC2** | Runs Nginx → Gunicorn → Flask under systemd | Unprivileged `dms` user; code is read-only to the app; IMDSv2; Session Manager instead of open SSH |
| **S3** | Stores the files | Block Public Access, versioning, default SSE-KMS with Bucket Keys; bucket policy **denies non-TLS requests and any upload not encrypted with our key**; lifecycle rule for old versions |
| **RDS (PostgreSQL)** | Users, folders, document metadata, audit log | Not publicly accessible; security group allows only the app server; storage encrypted with KMS; TLS with certificate verification |
| **IAM** | Instance role for the app | Allowed only `Put/Get/DeleteObject` on `users/*` in one bucket, plus KMS use **only via S3** (`kms:ViaService`); no long-lived keys |
| **KMS** | Customer-managed key for S3 (and RDS) encryption | Automatic yearly rotation; usage visible in CloudTrail |

## Application security

- **Authorisation on every query.** Each query is scoped to `user_id = current_user`. Another user's document returns **404**, so its existence isn't revealed. Document IDs are UUIDs, so they can't be enumerated.
- **Passwords and sign-in.** Passwords are hashed with scrypt. Unknown emails still go through a password hash, so response timing doesn't reveal which emails are registered. Login and registration are rate-limited, and the session is cleared on login.
- **Request protection.** CSRF tokens on every form. Safe `next=` redirects only.
- **Response headers.** A strict Content-Security-Policy, plus `X-Frame-Options`, `nosniff`, `no-store` on private pages, and HSTS when served over HTTPS.
- **Upload validation.** Filenames are cleaned and never used in S3 keys. Files are allowed by extension *and* their content must match the declared type. SQL `LIKE` wildcards in search are escaped.

## Tech stack

Python 3.12 · Flask 3 · SQLAlchemy 2 · Flask-Login · Flask-WTF · Flask-Limiter · boto3 · psycopg2 · Gunicorn · Nginx · PostgreSQL 16+ · pytest · moto · GitHub Actions

## Project structure

```
app/
  __init__.py          app factory, security headers, error pages, CLI (init-db, check-db, check-aws)
  config.py            settings from environment variables
  models.py            User, Folder, Document, AuditLog
  auth/routes.py       register / login / logout
  documents/routes.py  browse, upload, download, edit, move, folders, search, delete, activity
  services/storage.py  S3 + KMS wrapper (uploads, presigned URLs, self-test)
  services/files.py    allowed types, magic-byte checks, filename cleaning
  templates/, static/  Jinja templates, CSS, a little JS (no build step)
aws/                   IAM policy, bucket policy, lifecycle rule, EC2 trust policy
deploy/                setup_ec2.sh, systemd unit, nginx config, `dms` CLI helper
docs/                  DEPLOYMENT.md, schema.sql, screenshots
tests/                 47 pytest tests (S3/KMS mocked with moto)
```

## Run locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
```

Then edit `.env`:

- Set `APP_ENV=development`.
- Comment out the `DB_*` lines to use local SQLite.
- Set `S3_BUCKET` and `KMS_KEY_ARN` to your real bucket and key.

Your local AWS credentials (`aws configure`) need the same permissions as the EC2 role. Then:

```bash
flask init-db
flask check-aws
flask run          # http://127.0.0.1:5000
```

## Tests

```bash
pytest -q                                   # SQLite + moto (no AWS account needed)
TEST_DATABASE_URL=postgresql+psycopg2://user:pass@localhost:5432/dms_test pytest -q   # against PostgreSQL
```

The tests cover:

- objects really are stored with `aws:kms` and the right key ID;
- one user can't view, download, edit, delete or search another user's files or folders;
- presigned URLs expire in 60 s;
- rejection of disallowed types, disguised files, empty files and over-quota uploads;
- rollback when S3 fails;
- LIKE-wildcard escaping, rate limiting, open-redirect protection and security headers.

CI runs the suite against both SQLite and PostgreSQL 16.

## Deploy to AWS

See **[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)** for the console walkthrough, which covers:

- KMS key, then S3 bucket, then IAM role, then security groups, then EC2, then RDS;
- installing the app with one script and verifying it;
- optional HTTPS;
- troubleshooting and clean-up.

## Screenshots
Taken from the live deployment on AWS (EC2, Mumbai region).

| Sign in | Dashboard |
|---|---|
| ![Login](docs/screenshots/01-login.png) | ![Dashboard](docs/screenshots/02-dashboard.png) |
| **Folder view** | **Another user opening my document gets 404** |
| ![Folder](docs/screenshots/03-folder.png) | ![404](docs/screenshots/04-not-yours.png) |

### Security proof (AWS console)

| Object encrypted with SSE-KMS (customer-managed key) | Direct S3 URL is blocked |
|---|---|
| ![SSE-KMS](docs/screenshots/05-s3-encryption.png) | ![AccessDenied](docs/screenshots/06-s3-access-denied.png) |

**Presigned download links expire after 60 seconds:**

![Expired link](docs/screenshots/07-link-expired.png)

## Possible next steps

- Infrastructure as code (Terraform or CloudFormation) for the whole stack.
- An Application Load Balancer with an ACM certificate, and an Auto Scaling group across two AZs.
- Direct-to-S3 uploads with presigned POST for large files.
- Document version history (S3 versioning is already on), sharing links, and malware scanning on upload.
- Secrets Manager for the DB password; CloudWatch alarms and log shipping.
