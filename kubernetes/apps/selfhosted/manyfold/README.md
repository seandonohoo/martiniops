# manyfold

Manyfold at `https://manyfold.martiniops.com` (internal gateway), signing in through Authentik.

The SQLite database and the model library (`/data/libraries/main`) share the `manyfold` PVC on `ceph-block`.

## Backups

| What                         | Where                                     | Kept                                        |
| ---------------------------- | ----------------------------------------- | ------------------------------------------- |
| Hourly kopiur snapshot       | fastnas, mirrored nightly to slownas      | 24 hourly, 7 daily, 4 weekly                |
| `manyfold-backup`, 09:15 UTC | slownas, `fastnas-backup/restic/manyfold` | 14 daily, 8 weekly, **one a month forever** |

The restic repository's password is `KOPIA_PASSWORD` from the `kopiur` 1Password item; changing it there locks
you out of this repository until you `restic key add` the new one. Alerts are in `kopiur-system/fastnas-mirror`.

### Restore

Use kopiur for a recent rollback of the whole app (see `kopiur-system/fastnas-mirror/README.md`), and restic to
get back a deleted model or go further back. This runs a restic script with the whole PVC mounted at `/data`:

```sh
manyfold_restic() {
  kubectl create job -n selfhosted "$1" --from=cronjob/manyfold-backup --dry-run=client -o yaml \
    | SCRIPT="$2" yq '.spec.template.spec |= (
        del(.initContainers)
        | .containers[0].command = ["/bin/sh", "-c", strenv(SCRIPT)]
        | .containers[0].volumeMounts |= (map(select(.mountPath != "/data/*")) + [{"name": "data", "mountPath": "/data"}])
      )' \
    | kubectl apply -f -
  kubectl wait -n selfhosted --for=jsonpath='{.status.ready}'=1 "job/$1" --timeout=2m
  kubectl logs -n selfhosted "job/$1" -f
}
```

**Get models back.** Find the folder, then restore it. Manyfold can stay up; rescan the library afterwards.

```sh
manyfold_restic manyfold-find 'restic snapshots; restic find --host manyfold "*part of the name*"'
manyfold_restic manyfold-restore 'restic restore <snapshot ID> --target / --include "/data/libraries/main/<folder>"'
kubectl delete job -n selfhosted manyfold-find manyfold-restore
```

## Secrets

Goes in the 1Password vault `home-infra-vault`. This generates every value:

```sh
op item create --vault home-infra-vault --category "Secure Note" --title manyfold \
  "MANYFOLD_SECRET_KEY[password]=$(openssl rand -hex 64)" \
  "MANYFOLD_CLIENT_ID[text]=$(openssl rand -hex 20)" \
  "MANYFOLD_CLIENT_SECRET[password]=$(openssl rand -hex 48)"
```

## Authentik setup

Create an OAuth2/OpenID provider and an application, both named `manyfold` (the slug has to be `manyfold`):

- **Client type:** Confidential
- **Client ID / Client Secret:** paste the values from the `manyfold` 1Password item
- **Redirect URI (strict):** `https://manyfold.martiniops.com/users/auth/openid_connect/callback`
- **Signing key:** any certificate, e.g. the self-signed one
- **Scopes:** `openid`, `profile`, `email`
- **Subject mode:** leave the default (hashed user ID). Manyfold keys users on `sub`, so changing it later
  orphans everyone's account.

Create a group `manyfoldUser` and **bind it to the application**. Without a binding, every Authentik user can
sign in.

## First sign-in

On an empty database, create the library before signing in. Until one exists, Manyfold drops every Authentik
sign-in and sends you back to the sign-in page
([manyfold#7819](https://github.com/manyfold3d/manyfold/issues/7819)). The restart makes every process load it:

```sh
kubectl exec -n selfhosted deploy/manyfold -c app -- sh -c \
  'cd /app && bin/manyfold libraries create --name=main --path=/data/libraries/main'
kubectl rollout restart -n selfhosted deploy/manyfold
```

**The first person to sign in becomes the admin**, so do that yourself before adding anyone else to the group.

Manyfold doesn't read Authentik groups. Everyone after the first gets the `member` role, which can view but not
upload; change roles in Manyfold's user settings.

There is no local password login. If Authentik is down, nobody can sign in.
