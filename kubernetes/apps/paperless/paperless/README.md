# paperless

Paperless-ngx at `https://paperless.martiniops.com` (internal gateway only), signing in through Authentik. It
holds sensitive personal documents, so it's locked down further than the other apps.

## Rollout

Don't add real documents until every box is ticked.

- [x] Design tested in a throwaway namespace: encrypted volume (write, snapshot, restore, expand), the
      locked-down pod (upload, OCR, search), blocked egress, and a kopiur backup
- [x] Export → restic → import into a fresh Paperless, and a kopiur restore, tested the same way
- [x] 1Password items created ([Secrets](#secrets))
- [x] Authentik provider, application and groups created ([Authentik setup](#authentik-setup))
- [x] `paperless` bucket created on fastnas ([Bucket](#bucket))
- [x] Deployed, and first sign-in done straight away (see the warning in
      [Authentik setup](#authentik-setup))
- [x] Dummy document uploaded, then restored from both [kopiur](#roll-the-app-back-kopiur) and
      [restic](#get-the-documents-without-the-cluster-restic)
- [ ] Backup password and 1Password Emergency Kit on paper, away from the house
- [ ] Offsite copy of `fastnas-backup` confirmed: a versioned, encrypted Hyper Backup job to B2 rather than
      Cloud Sync, with one test restore

Later: import whatever is in the existing `paperless` share on slownas, and encrypt the nodes' system disks (see
[What this protects against](#what-this-protects-against)).

## Design

| Choice                                                 | Why                                                                                                                                    |
| ------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------- |
| SQLite, not Postgres                                   | The database holds the full text of every document, and the CNPG backups aren't encrypted. One volume also means one consistent backup |
| `ceph-block-encrypted` (LUKS) for documents and `/tmp` | Neither the Ceph disks nor the nodes' system disks are encrypted, so an `emptyDir` would leave plaintext on them                       |
| Own namespace with `restricted` pod security           | Non-root, no capabilities, read-only root file system, no service account token                                                        |
| No egress except Authentik, not even DNS               | A malicious PDF that exploits the OCR tools has nowhere to send anything. Authentik's address is pinned in `hostAliases`               |
| Valkey in the same pod, memory only                    | No network exposure and nothing on disk                                                                                                |
| Own bucket and backup password                         | The password shared by the other apps can't open these backups                                                                         |
| Scanner uploads over SFTP into the encrypted volume    | A scan folder on the NAS would hold documents unencrypted. See [Scanner](#scanner)                                                     |
| No mail import or AI                                   | Neither is needed, and both would need egress                                                                                          |

### What this protects against

- **A stolen or discarded Ceph disk or NAS:** protected. Documents and backups on them are encrypted.
- **A stolen node: not protected yet.** The Kubernetes secrets, including the volume passphrase, are on the
  node's unencrypted system disk, next to its Ceph disk. Fixing it means setting `encryptDisk: true` in
  `talos/topf.yaml` and wiping and rejoining the nodes one at a time.
- **Someone with cluster admin or your Authentik login:** not protected. Require MFA in Authentik.
- **Logs:** Paperless logs file names and titles, which end up in VictoriaLogs on unencrypted Ceph. Document
  text isn't logged.

## Secrets

Both items go in the 1Password vault `home-infra-vault`. This generates every value:

```sh
op item create --vault home-infra-vault --category "Secure Note" --title ceph-encryption \
  "CEPH_ENCRYPTION_PASSPHRASE[password]=$(openssl rand -hex 32)"
op item create --vault home-infra-vault --category "Secure Note" --title paperless \
  "PAPERLESS_SECRET_KEY[password]=$(openssl rand -hex 48)" \
  "PAPERLESS_BACKUP_PASSWORD[password]=$(openssl rand -hex 24)" \
  "PAPERLESS_CLIENT_ID[text]=$(openssl rand -hex 20)" \
  "PAPERLESS_CLIENT_SECRET[password]=$(openssl rand -hex 48)" \
  "PAPERLESS_SCANNER_PASSWORD[password]=$(openssl rand -hex 12)" \
  "PAPERLESS_SCANNER_HOST_KEY[password]=$(cd "$(mktemp -d)" && ssh-keygen -q -t rsa -b 3072 -N '' -f key && base64 <key | tr -d '\n')"
```

**Never change `CEPH_ENCRYPTION_PASSPHRASE` or `PAPERLESS_BACKUP_PASSWORD` in 1Password on their own.** The
first makes every encrypted volume unreadable, and the second locks you out of both backup repositories.
Restoring a backup doesn't need the Ceph passphrase.

## Authentik setup

Create an OAuth2/OpenID provider and an application, both named `paperless` (the slug has to be `paperless`):

- **Client type:** Confidential
- **Client ID / Client Secret:** paste the values from the `paperless` 1Password item
- **Redirect URI (strict):** `https://paperless.martiniops.com/accounts/oidc/authentik/login/callback/`
- **Signing key:** any certificate, e.g. the self-signed one
- **Scopes:** `openid`, `profile`, `email`. `profile` carries the `groups` claim.

Create two groups and **bind both to the application**. Without a binding, every Authentik user can sign in.

| Authentik group  | Access                                                                       |
| ---------------- | ---------------------------------------------------------------------------- |
| `paperlessAdmin` | Superuser, re-applied on every sign-in. Put yourself here                    |
| `paperlessUser`  | Can sign in, but sees nothing until an admin grants permissions in Paperless |

> **Sign in as soon as it's up.** Until the first account exists, Paperless lets anyone who can reach it
> register, and makes them an admin. Afterwards, check that yours is the only one:
>
> ```sh
> kubectl exec -n paperless deploy/paperless -c app -- python3 manage.py shell -c \
>   "from django.contrib.auth.models import User; print(list(User.objects.values_list('username','is_superuser')))"
> ```

There is no local password login. If Authentik is down, `manage.py createsuperuser` in the pod gives you an
account, but you also have to turn off `PAPERLESS_DISABLE_REGULAR_LOGIN` to use it.

## Bucket

kopiur doesn't create buckets, and `fastnas-mirror` fails if one is missing. Create it before deploying:

```sh
kubectl create job -n kopiur-system paperless-bucket --from=cronjob/fastnas-mirror --dry-run=client -o yaml \
  | yq '.spec.template.spec.containers[0].command = ["rclone", "mkdir", "fastnas:paperless"]' \
  | kubectl apply -f -
```

## Storage

The `paperless` volume is 100Gi. To grow it, raise `KOPIUR_CAPACITY` in `ks.yaml` and the backup's `work` volume
in `helmrelease.yaml` together: the nightly export needs room for a full copy. Ceph volumes can't shrink. Past
about 200 GB, consider moving only the document files to fastnas, which would leave them unencrypted there.

## Scanner

![How a document gets from the scanner into Paperless and its views](document-flow.png)

The Brother ADS-3300W (fixed IP `10.26.50.120`) sends scans over SFTP to the `scanner` container, which writes
them to `/scan` on the encrypted volume. Paperless imports them from there and deletes the originals. The
login can only add files; it can't read, change or delete anything, and the network policy only lets the
scanner's address in.

In the scanner's web page, **Scan > Scan to FTP/SFTP/Network > SFTP**, create two profiles:

| Setting         | Normal scans                                         | Private scans |
| --------------- | ---------------------------------------------------- | ------------- |
| Profile name    | `Paperless`                                          | `Private`     |
| Host address    | `10.26.10.124`                                       | same          |
| Port            | `22`                                                 | same          |
| Username        | `scanner`                                            | same          |
| Auth. method    | Password (`PAPERLESS_SCANNER_PASSWORD` in 1Password) | same          |
| Store directory | `paperless` (no leading slash)                       | `private`     |

Use PDF, 300 dpi, two-sided, skip blank pages, one document per scan. If the scanner wants the server's
public key: `ssh-keyscan -t rsa` only works from the scanner's address, so derive it from the private key in
1Password with `base64 -d | ssh-keygen -y -f /dev/stdin`.

These workflows live in Paperless's database, not in git:

| Workflow                         | Does                                                                        |
| -------------------------------- | --------------------------------------------------------------------------- |
| Scanner: set owner               | Makes `seand` the owner; a scan without one is visible to every user        |
| Scanner: mark private            | Adds the `private` tag to anything from `/scan/private`                     |
| Share new uploads with household | Shares every new document with `household`, unless it has the `private` tag |

## Backups

| What                                            | Where                                                                   | When             | Kept                          |
| ----------------------------------------------- | ----------------------------------------------------------------------- | ---------------- | ----------------------------- |
| The whole volume (kopiur)                       | S3 bucket `paperless` on fastnas, mirrored to `s3/paperless` on slownas | Hourly           | 24 hourly, 7 daily, 4 weekly  |
| Documents and metadata, readable names (restic) | `slownas:/volume1/fastnas-backup/restic/paperless`                      | Daily, 09:45 UTC | 7 daily, 4 weekly, 12 monthly |

The `kopiur/sync` component flushes the volume to disk just before each kopiur snapshot. Without it, a document
uploaded in the last ~30 seconds came back empty from a test restore.

Both are encrypted with `PAPERLESS_BACKUP_PASSWORD`. Deleted documents also stay in Paperless's trash for 30
days. `FastnasBackupStale` and `FastnasBackupMissing` cover the restic job.

### Roll the app back (kopiur)

```sh
flux suspend ks paperless -n paperless
kubectl scale deploy paperless -n paperless --replicas=0
kubectl delete pvc paperless -n paperless
flux resume ks paperless -n paperless   # recreates the PVC from the latest snapshot
```

To go back further, set `spec.source.fromPolicy.offset` on the `Restore` (1 = the one before latest) before
resuming.

### Get the documents without the cluster (restic)

On any computer with restic and the slownas `fastnas-backup` share mounted:

```sh
export RESTIC_REPOSITORY=/Volumes/fastnas-backup/restic/paperless   # asks for PAPERLESS_BACKUP_PASSWORD
restic snapshots
restic find '*passport*'
restic restore latest --target ~/paperless-restore
```

The files are under `work/export/originals/<year>/<correspondent>/<title>`. They're **unencrypted** once
restored, so delete them when you're done.

To rebuild Paperless from the export, start an empty instance of the **same version** and run
`document_importer` on the restored `work/export` folder. Tags, dates and correspondents come back too.
