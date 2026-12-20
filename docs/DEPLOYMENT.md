# Deploying DocVault on AWS — step by step

This guide uses the AWS web console, so you see every service and setting yourself. Plan on 60–90 minutes the first time.

**Region:** everything below uses **Asia Pacific (Mumbai) `ap-south-1`**. Any region works. Use the **same region for every resource**, and switch the region selector (top-right in the console) before each step.

```
Order:  0 Prep → 1 GitHub → 2 KMS key → 3 S3 bucket → 4 IAM role → 5 Security groups
        → 6 EC2 → 7 RDS → 8 Install app → 9 Configure → 10 Test → 11 HTTPS (optional) → Clean up
```

Keep a notes file open. You'll copy these values as you go:

| Value | Example | Where you get it |
|---|---|---|
| `KMS_KEY_ARN` | `arn:aws:kms:ap-south-1:123456789012:key/1a2b...` | Step 2 |
| `S3_BUCKET` | `docvault-priya-48213` | Step 3 |
| `DB_HOST` | `docvault-db.abc123.ap-south-1.rds.amazonaws.com` | Step 7 |
| `DB_PASSWORD` | the password you choose | Step 7 |
| EC2 public IP | `13.233.x.x` | Step 6 |

---

## 0. Prep: account and cost guard-rails

1. Sign in as an **IAM user or IAM Identity Center user with admin rights**, not the root user. Turn on MFA for the root user.
2. **Set a budget alert first.** Go to *Billing and Cost Management → Budgets → Create budget → Use a template → Zero spend budget* (or a monthly cost budget of $5). Enter your email.
3. **Know what costs money.** New AWS accounts (created on or after 15 July 2025) get Free Tier **credits** instead of the old 12-month free usage. The credits expire after 6 months. This project fits within them if you **stop or delete resources when you aren't demoing**. What keeps charging:
   - The EC2 instance while it runs. A stopped instance still pays for its disk.
   - The RDS instance while it runs. You can stop it for up to 7 days at a time, then it starts again by itself.
   - The KMS customer-managed key: about $1/month.
   - A public IPv4 address: about $0.005/hour.
   - See **Clean up** at the end.

## 1. Put the code on GitHub

On your laptop:

```bash
cd aws-document-management-system
git init && git add . && git commit -m "DocVault: document management system on AWS"
# create an empty repo on github.com first, then:
git remote add origin https://github.com/<your-username>/aws-document-management-system.git
git branch -M main && git push -u origin main
```

`.gitignore` already keeps `.env` and keys out of git. The included GitHub Actions workflow runs the tests on every push.

## 2. AWS KMS: create the encryption key

*KMS → Customer managed keys → Create key*

1. **Key type:** Symmetric. **Key usage:** Encrypt and decrypt. Click *Next*.
2. **Alias:** `docvault-key`. **Description:** `Encrypts DocVault documents`. Click *Next*.
3. **Key administrators:** select your own IAM user. Click *Next*.
4. **Key users:** leave empty. The app's IAM role gets permission in step 4. This works because the default key policy allows IAM policies in your account to grant access.
5. Click *Finish*. Open the key and **copy its ARN** → `KMS_KEY_ARN`.
6. On the key's *Key rotation* tab, turn on **automatic key rotation** (yearly).

## 3. Amazon S3: create the private bucket

*S3 → Create bucket*

| Setting | Value |
|---|---|
| Bucket type | General purpose |
| Bucket name | `docvault-<yourname>-<random digits>`, lowercase, **no dots** → `S3_BUCKET` |
| Object Ownership | ACLs disabled (recommended) |
| Block *all* public access | **On** (all four boxes) |
| Bucket Versioning | **Enable** (protects against accidental deletes) |
| Default encryption | **SSE-KMS** → *Choose from your AWS KMS keys* → `docvault-key` |
| Bucket Key | **Enable** (fewer KMS calls, lower cost) |

Click *Create bucket*. Then open the bucket:

1. **Permissions → Bucket policy → Edit.** Paste [`aws/s3-bucket-policy.json`](../aws/s3-bucket-policy.json). Replace `YOUR_BUCKET_NAME` (3 places) and `YOUR_KMS_KEY_ARN` (1 place). Save.
   - The policy denies any request without TLS, and any upload that isn't encrypted with *your* key.
   - Because of this, uploading through the S3 console's *Upload* button will be denied. That's intended: all uploads go through the app.
2. *(Recommended)* **Management → Create lifecycle rule:**
   - Name: `expire-old-versions`. Prefix: `users/`.
   - Tick **Permanently delete noncurrent versions of objects** and set 30 days.
   - Tick **Delete expired object delete markers or incomplete multipart uploads**, then **Delete incomplete multipart uploads**, and set 7 days.

   The same rule is in [`aws/s3-lifecycle.json`](../aws/s3-lifecycle.json) if you use the CLI.

## 4. IAM: a least-privilege role for the EC2 instance

The server never stores AWS access keys. It gets short-lived credentials from an IAM role attached to the instance.

**4a. Policy:** *IAM → Policies → Create policy → JSON*

1. Paste [`aws/iam-ec2-role-policy.json`](../aws/iam-ec2-role-policy.json) and replace:
   - `YOUR_BUCKET_NAME`
   - `YOUR_KMS_KEY_ARN`
   - `YOUR_REGION` (e.g. `ap-south-1`)
2. Name it `DocVaultAppPolicy` and create it.

What it allows:
- Read, write and delete objects **only under `users/*`** in your bucket. There's no ListBucket and no other buckets.
- Use the KMS key **only through S3** (the `kms:ViaService` condition), and only to `GenerateDataKey` / `Decrypt`.

**4b. Role:** *IAM → Roles → Create role*

1. **Trusted entity:** AWS service → **EC2**. Click *Next*.
2. Attach two policies:
   - `DocVaultAppPolicy`
   - `AmazonSSMManagedInstanceCore`, so you can open a shell through Session Manager without opening SSH.
3. Name it `DocVaultEC2Role` and create it.

## 5. Security groups (the network firewall)

*EC2 → Security Groups → Create security group*. Use the default VPC for both.

**`docvault-web-sg`**, for the EC2 instance. Inbound rules:

| Type | Port | Source |
|---|---|---|
| HTTP | 80 | Anywhere-IPv4 `0.0.0.0/0` |
| HTTPS | 443 | Anywhere-IPv4. Only needed for step 11. |
| SSH | 22 | **My IP**. Optional: skip it if you'll use Session Manager. |

**`docvault-db-sg`**, for RDS. Inbound rules:

| Type | Port | Source |
|---|---|---|
| PostgreSQL | 5432 | **Custom → `docvault-web-sg`** (pick the security group, not an IP) |

The result is that the database accepts connections only from the app server. It isn't reachable from the internet.

## 6. Amazon EC2: launch the server

*EC2 → Instances → Launch instances*

| Setting | Value |
|---|---|
| Name | `docvault-server` |
| AMI | **Amazon Linux 2023** (64-bit x86) |
| Instance type | `t3.micro` (Free-Tier eligible; `t3.small` if you want more headroom) |
| Key pair | Create one if you want SSH. Otherwise choose *Proceed without a key pair* and use Session Manager. |
| Network settings → Edit | default VPC, **Auto-assign public IP: Enable**, *Select existing security group* → `docvault-web-sg` |
| Storage | 10 GiB gp3 |
| Advanced details → IAM instance profile | **`DocVaultEC2Role`** |
| Advanced details → Metadata version | V2 only (token required). This is the default. |

Click *Launch instance*. Copy the **Public IPv4 address** once it's running.

## 7. Amazon RDS for PostgreSQL: create the database

*RDS → Databases → Create database*

| Setting | Value |
|---|---|
| Creation method | **Standard create** |
| Engine | **PostgreSQL**, default (latest) version |
| Templates | **Free tier** if offered, otherwise *Dev/Test* |
| Availability | **Single-AZ** DB instance (Multi-AZ doubles the cost) |
| DB instance identifier | `docvault-db` |
| Master username | `dms_admin` |
| Credentials management | **Self managed**. Choose a strong password using letters, digits, `-` and `_` only → `DB_PASSWORD` |
| Instance class | Burstable, smallest offered (e.g. `db.t4g.micro`) |
| Storage | gp3, 20 GiB, **untick storage autoscaling** |
| Compute resource | *Don't connect to an EC2 compute resource* (we use our own security groups) |
| VPC | Default VPC |
| Public access | **No** |
| VPC security group | *Choose existing* → `docvault-db-sg`. Remove `default`. |
| Monitoring | Leave Performance Insights / Enhanced Monitoring off to save cost |
| Additional configuration → **Initial database name** | **`dms`** (easy to miss!) |
| Backup retention | 1–7 days |
| Encryption | **Enable**. AWS KMS key: `docvault-key` (or the default `aws/rds`) |

Click *Create database* and wait about 10 minutes for the status to change to **Available**. Then open it and copy the **Endpoint** → `DB_HOST`.

> Recent PostgreSQL versions on RDS force SSL by default (`rds.force_ssl = 1`). The app connects with `sslmode=verify-full` and checks the server's certificate against the RDS CA bundle.

## 8. Install the app on EC2

Connect: *EC2 → Instances → select `docvault-server` → Connect → **Session Manager** → Connect*. Session Manager opens as `ssm-user`, so switch:

```bash
sudo su - ec2-user
```

Then run:

```bash
sudo dnf install -y git
git clone https://github.com/<your-username>/aws-document-management-system.git
cd aws-document-management-system
sudo bash deploy/setup_ec2.sh
```

The script:
- installs Python 3.12, Nginx and dependencies;
- creates an unprivileged `dms` user;
- copies the code to `/opt/dms/app` (root-owned, read-only to the app);
- creates a virtualenv;
- downloads the RDS CA bundle;
- generates a random `SECRET_KEY` in `/opt/dms/.env`;
- installs the `docvault` systemd service, the Nginx reverse proxy and a `dms` helper command.

## 9. Configure

```bash
sudo nano /opt/dms/.env
```

Fill in `DB_HOST`, `DB_PASSWORD`, `S3_BUCKET` and `KMS_KEY_ARN`. Keep `AWS_REGION` matching your region. Use the **full key ARN**, because the bucket policy compares against it exactly. Don't add quotes. Save with `Ctrl+O`, `Enter`, then `Ctrl+X`.

There are no AWS access keys in this file. boto3 gets temporary credentials from the instance role automatically.

## 10. Initialise, start and test

```bash
dms check-db      # expect: Connected: PostgreSQL ... / TLS in use: True
dms check-aws     # expect: server_side_encryption: aws:kms ... "S3 + KMS look good."
dms init-db       # creates the tables
sudo systemctl restart docvault
curl -s http://localhost/health   # {"database":"ok","status":"ok"}
```

Open `http://<EC2-public-IP>/` in your browser, then:

1. **Register** an account, create a folder and upload a PDF.
2. **Prove the encryption:** open your bucket in the S3 console → `users/1/` → click the object → *Properties → Server-side encryption settings*. It should show **SSE-KMS** with your key ARN.
3. **Prove the bucket is private:** copy the object's *Object URL* into a browser. You get `AccessDenied`.
4. **Prove access control:** register a second account in a private window, then paste a document URL from the first account (`/documents/<id>`). You get a 404.
5. **Prove the download links expire:** click *Download*, copy the long S3 URL from the address bar, and open it again after 60 seconds. You get `Request has expired`.
6. Check the **Activity** page for the audit trail.

Take screenshots for your README and portfolio while it's running.

## 11. Optional: a stable IP and HTTPS

**Elastic IP.** The public IP changes every time you stop and start the instance. To keep it fixed:

1. *EC2 → Elastic IPs → Allocate*.
2. *Actions → Associate* with `docvault-server`.

Release the Elastic IP when you're done.

**HTTPS with a free domain.** You need a domain pointing to your IP. A free subdomain from [duckdns.org](https://www.duckdns.org) works.

```bash
sudo sed -i 's/server_name _;/server_name yourname.duckdns.org;/' /etc/nginx/conf.d/docvault.conf
sudo nginx -t && sudo systemctl reload nginx
sudo dnf install -y certbot python3-certbot-nginx
sudo certbot --nginx -d yourname.duckdns.org      # choose to redirect HTTP to HTTPS
sudo systemctl enable --now certbot-renew.timer   # automatic renewal
sudo sed -i 's/^SESSION_COOKIE_SECURE=.*/SESSION_COOKIE_SECURE=true/' /opt/dms/.env
sudo systemctl restart docvault
```

Make sure port 443 is open in `docvault-web-sg`.

## Deploying updates

```bash
cd ~/aws-document-management-system && git pull && sudo bash deploy/setup_ec2.sh
```

## Logs and troubleshooting

```bash
sudo systemctl status docvault        # is the app running?
sudo journalctl -u docvault -n 100    # app logs (Gunicorn + Flask)
sudo tail -n 50 /var/log/nginx/error.log
```

| Symptom | Likely cause and fix |
|---|---|
| **502 Bad Gateway** | The app isn't running. Check `journalctl -u docvault`. It's usually a missing or incorrect value in `.env`. |
| `check-db` hangs or times out | Security groups: `docvault-db-sg` must allow 5432 from **`docvault-web-sg`**. Also check that RDS is in the same VPC and that `DB_HOST` is correct. |
| `password authentication failed` | Wrong `DB_PASSWORD` or `DB_USER`. |
| `database "dms" does not exist` | You skipped *Initial database name*. Set `DB_NAME=postgres` (the built-in database) in `.env`, then run `dms init-db`. |
| `certificate verify failed` | `DB_SSLROOTCERT` path is wrong. Re-run the setup script, or set `DB_SSLMODE=require` temporarily. |
| `Unable to locate credentials` | The IAM role isn't attached. *EC2 → Actions → Security → Modify IAM role* → `DocVaultEC2Role`. |
| `AccessDenied` on **PutObject** | `KMS_KEY_ARN` in `.env` must exactly equal the ARN in the bucket policy, or the bucket name is wrong in the IAM policy. |
| `AccessDenied` mentioning **KMS** | The region in `kms:ViaService` doesn't match, or the key ARN is wrong in the IAM policy. |
| `SECRET_KEY is not set` | `/opt/dms/.env` is missing it. Re-run the setup script or add one. |
| Uploads over ~25 MB fail | That's the intended limit (`MAX_UPLOAD_MB`). Raise it in `.env` and `client_max_body_size` in Nginx together. |

## Clean up (stop all charges)

Delete in this order:

1. **EC2:** terminate `docvault-server`. Release any Elastic IP.
2. **RDS:** delete `docvault-db`. Untick *Create final snapshot* and tick *Delete automated backups*.
3. **S3:** select the bucket → **Empty** (this removes all versions) → **Delete**.
4. **KMS:** *Key actions → Schedule key deletion* (7–30 days). Do this last, because data encrypted with the key becomes unreadable.
5. Optionally delete the security groups, `DocVaultEC2Role` and `DocVaultAppPolicy`. These are free.
