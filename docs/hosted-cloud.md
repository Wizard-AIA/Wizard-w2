# Hosted Cloud Mode Deployment Guide (Free & Always-On)

Wizard's hosted cloud deployment lets landing-page visitors launch the browser UI (`Wizard-w2/frontend`) with zero downloads while keeping local, hybrid, and CLI workflows completely separate.

## Architecture Overview

- **Marketing site (`wizard-website`)**: Static Next.js app on Vercel (`https://wizardw2.vercel.app`) with **Launch Cloud App** CTAs pointing to `NEXT_PUBLIC_CLOUD_APP_URL`.
- **Cloud frontend (`Wizard-w2/frontend`)**: Separate free Vercel project pointing `NEXT_PUBLIC_API_URL` at your HTTPS backend domain.
- **Always-on backend (`Wizard-w2/backend` + Redis + Caddy)**: Hosted on **Oracle Cloud Infrastructure (OCI) Always Free** `VM.Standard.A1.Flex` (**2 OCPUs, 12 GB RAM**, Ubuntu 24.04 ARM64) running Docker sandbox containers natively over HTTPS/WSS.

> **Important OCI Reclamation Rule**: Always Free compute instances with <20% CPU, memory, and network utilization across 7 consecutive days can be reclaimed on Free Tier accounts. Upgrade to **Pay As You Go (PAYG)** in OCI Billing (stays **$0/month** as long as total usage stays within Always Free quotas: 1,500 OCPU-hours / 9,000 GB-hours monthly on Ampere A1, 200 GB block storage, 10 TB egress) and set a **$1 OCI Budget Alert**.

## How Hosted Mode Protects Your Server

When `HOSTED_MODE=true`:

1. **Preloaded Demo + BYOK Gate**:
   - First-time visitors can click **Preload Demo Data** or jump straight into the preloaded 3-table SaaS revenue dataset (`demo_orders.csv`, `demo_accounts.csv`, `demo_campaigns.csv`) plus business glossary for up to **5 free demo turns per session** (and **20 daily turns per IP**).
   - Uploading custom CSVs or continuing past 5 demo turns requires the visitor's own **OpenAI**, **Anthropic**, or **Gemini** key (`PUT /api/session/llm-keys`), stored only in that visitor's in-memory session and never persisted to disk.
2. **Per-Browser Session Capability Tokens**:
   - Creating a session returns `X-Session-Token` (and WebSocket `session_token`), required on every HTTP mutating/read call (`X-Session-Token` header), link download (`?token=`), and WebSocket reconnect (`wizard-session-token.<base64url>` subprotocol).
3. **Strict Multi-Tenant Lockdown**:
   - Forces `DATA_MODE=cloud-only`, `DATA_SCHEMA_ONLY=true` default (visitors with BYOK keys may opt into full rows for their own session), `EXECUTION_BACKEND=docker`, `SANDBOX_NETWORK_DISABLED=true`, `SANDBOX_MEM_LIMIT=512m`, `MAX_UPLOAD_BYTES=25MB`, `SESSION_TTL_SECONDS=1800`, and `SESSION_MAX_ACTIVE=16`.
   - Disables DB/cloud connectors (`/api/connections`), outbound web search tools, skill/model mutations, DLQ access, `/api/sessions` directory listing, `PATCH /api/config`, and `/api/providers/*/credentials` (returns `403`).

## Step 1: Provision OCI Always Free VM (ARM64)

1. In Oracle Cloud Console, create a Compute Instance:
   - **Image**: Ubuntu 24.04 Minimal aarch64
   - **Shape**: `VM.Standard.A1.Flex`, **2 OCPUs**, **12 GB RAM**, **100 GB Boot Volume**
   - Assign a reserved public IPv4 address (e.g., `203.0.113.10`).
2. In the VCN Security List (and VM firewall `iptables`/`ufw`), allow inbound TCP **22**, **80**, and **443**.
3. SSH into the VM and install Docker Engine + Compose plugin:

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
# Re-login so docker group applies
```

## Step 2: Build the ARM64 Sandbox & Start Hosted Stack

```bash
git clone https://github.com/Wizard-AIA/Wizard-w2.git
cd Wizard-w2

# Build the offline analysis sandbox image for ARM64
docker build --build-arg SANDBOX_TIER=standard -t wizard-sandbox:standard backend/docker

# Configure hosted environment and Caddy TLS domain
cp deploy/hosted/.env.hosted.example deploy/hosted/.env.hosted
cp deploy/hosted/Caddyfile.example deploy/hosted/Caddyfile
```

Edit `deploy/hosted/.env.hosted`:
- Set `GEMINI_API_KEY` (only used for capped demo turns on sample data).
- Set `CADDY_DOMAIN` to your domain (`api.example.com`) or zero-config wildcard TLS via `<YOUR_OCI_PUBLIC_IP>.sslip.io`.
- Set `HOSTED_FRONTEND_URL` and `CORS_ALLOW_ORIGINS` to your Vercel cloud frontend origin.

Start the stack from repo root:

```bash
docker compose -f deploy/hosted/docker-compose.hosted.yml --env-file deploy/hosted/.env.hosted up -d --build
```

Verify readiness:

```bash
curl -fsS https://<YOUR_CADDY_DOMAIN>/health/ready
```

## Step 3: Deploy the Cloud Frontend on Vercel

1. Create a new Vercel project importing `Wizard-AIA/Wizard-w2` with **Root Directory** set to `frontend`.
2. Add environment variable:
   - `NEXT_PUBLIC_API_URL=https://<YOUR_CADDY_DOMAIN>`
3. Deploy (e.g. `https://wizardw2-cloud.vercel.app`) and confirm that URL matches `HOSTED_FRONTEND_URL` and `CORS_ALLOW_ORIGINS` in `deploy/hosted/.env.hosted`.

## Step 4: Connect the Landing Page (`wizard-website`)

In your `wizard-website` Vercel project settings, set:

```env
NEXT_PUBLIC_CLOUD_APP_URL=https://wizardw2-cloud.vercel.app
```

Trigger a redeploy so the navigation bar and hero **Launch Cloud App** CTAs link straight to your hosted Cloud Mode deployment.
