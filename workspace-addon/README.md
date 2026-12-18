# Burgess Buddy — Google Workspace Add-on

Google Apps Script (CardService) add-on for **Gmail**, **Google Drive**, and **Google Sheets**, backed by `BurgessPortalBackEnd` (`/api/workspace-addon/*`) and `burgess-buddy` Python skills.

---

## 1. GCP Project Decision & Setup (5 minutes)

You have two good options — both cost **$0** for an internal Workspace Add-on:

- **Option A (Recommended — Dedicated Project):** Create a small dedicated GCP project (e.g., `burgess-buddy-workspace-addon`) **inside your `burgess-inc.com` Google Workspace Organization**. Keeps Marketplace/OAuth admin cleanly separated from your Vertex AI billing project.
- **Option B (Reuse Existing):** Reuse your existing `burgess-buddy` / Vertex AI GCP project *if* it is already inside the `burgess-inc.com` Organization.

> **Important:** Whichever project you pick **must belong to the `burgess-inc.com` Google Workspace Organization** so you can set the OAuth Consent Screen to **Internal**. Internal apps skip Google's public app verification process completely.

### Steps in Google Cloud Console
1. Open the chosen GCP project in [Google Cloud Console](https://console.cloud.google.com/).
2. Go to **APIs & Services → OAuth consent screen**:
   - Choose **Internal** (only `@burgess-inc.com` users).
   - App name: `Burgess Buddy`, support email: your IT/admin `@burgess-inc.com` email.
   - Save.
3. Note your **Project Number** (from the GCP Dashboard / IAM Settings) — you will paste it into Apps Script below.

---

## 2. Backend Configuration (`BurgessPortalBackEnd`)

Add the following section to `BurgessApi/appsettings.json` (and `appsettings.Development.json` for local testing):

```json
"WorkspaceAddon": {
  "AllowedHostedDomain": "burgess-inc.com",
  "AllowedAudiences": [],
  "RequireAddonPermission": false,
  "DevUserEmail": "you@burgess-inc.com"
}
```

- **`AllowedHostedDomain`**: Enforces that the Google OIDC token comes from `burgess-inc.com` with a verified email.
- **`AllowedAudiences`**: Once you link the Apps Script project to your GCP project (Step 3), add the Apps Script OAuth Client ID (from **GCP Console → APIs & Services → Credentials**) here for strict audience pinning in production.
- **`RequireAddonPermission`**: Leave `false` during Phase 1 pilot (users still need `AI_SKILL_REPORTER` or `AI_SKILL_CONTRACTREADER` for underlying skills). Set to `true` when you want to gate the entire Add-on behind `AI_SKILL_WORKSPACEADDON`:

```sql
-- Optional: Seed AI_SKILL_WORKSPACEADDON in dbo.tblSecurityPermission
IF NOT EXISTS (SELECT 1 FROM dbo.tblSecurityPermission WHERE PermissionName = 'AI_SKILL_WORKSPACEADDON')
BEGIN
    INSERT INTO dbo.tblSecurityPermission (PermissionName, Description, deactivated)
    VALUES ('AI_SKILL_WORKSPACEADDON', 'Access Burgess Buddy Google Workspace Add-on', 0);
END
```

---

## 3. Push & Test Deploy with `clasp`

1. Install Google's Apps Script CLI (`clasp`) once:
   ```bash
   npm install -g @google/clasp
   clasp login
   ```
2. Create a new standalone Apps Script project (or copy `.clasp.json.example` to `.clasp.json` with an existing `scriptId`):
   ```bash
   cd workspace-addon
   clasp create --type standalone --title "Burgess Buddy Workspace Add-on" --rootDir src
   ```
3. Push the source files and open the Apps Script editor:
   ```bash
   clasp push --force
   clasp open
   ```
4. In the Apps Script editor:
   - Go to **Project Settings (gear icon) → Google Cloud Platform (GCP) Project → Change project** and paste your **GCP Project Number** from Step 1.
   - *(Optional, for staging/test backend)* Under **Project Settings → Script Properties**, add:
     - `BURGESS_API_BASE_URL` = `https://test-portal2backend.burgess-inc.com/BackEnd/api/workspace-addon`
   - Click **Deploy → Test deployments → Install**.
5. Open **Gmail**, **Google Drive**, or **Google Sheets** in your browser (signed into `@burgess-inc.com`) — the **Burgess Buddy** icon will appear in the right-hand side panel!

---

## 4. Domain-Wide Rollout (When Ready)

1. In GCP Console, enable the **Google Workspace Marketplace SDK**.
2. Configure **App Configuration** as **Private (My Organization)**, point the Gmail/Drive/Sheets Add-on deployment ID to your versioned Apps Script deployment.
3. Have a Google Workspace Admin install it for a pilot OU (or all `@burgess-inc.com` users) via **Admin Console → Apps → Google Workspace Marketplace apps**.
