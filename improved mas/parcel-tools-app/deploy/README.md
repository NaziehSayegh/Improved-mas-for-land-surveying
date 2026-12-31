# Parcel Tools on your phone (private website)

The same app as on Windows, running on a server that only you can sign in to.

## Before you start
- A hosting account that can run a Docker container **with a persistent disk**.
- Your Parcel Tools account email and password.
- Optional: your Firebase admin key file (needed for the admin panel). **Never commit it or paste it anywhere
  public.** Add it as a secret file in the hosting settings.

## Settings (environment variables)
| Name | Value |
|---|---|
| `PARCEL_TOOLS_OWNER_EMAIL` | Your account's email. Nobody else can sign in. |
| `PARCEL_TOOLS_PUBLIC_HOST` | The site's address without `https://`, e.g. `my-parcels.onrender.com` |
| `PARCEL_TOOLS_DATA` | Where the persistent disk is mounted (the image defaults to `/data`) |
| `PARCEL_TOOLS_SERVICE_ACCOUNT` | Optional: path of the admin key secret file |
| `PARCEL_TOOLS_DWG_CONVERTER` | Optional: a program that converts DWG to DXF (see below) |

## Deploy
Build from the `parcel-tools-app` folder:

```bash
docker build -f deploy/Dockerfile -t parcel-tools .
```

On a host that builds from GitHub, set the root folder to `improved mas/parcel-tools-app` and the Dockerfile
to `deploy/Dockerfile`. Mount the disk at `/data`, use HTTPS (hosts provide it), and run **one** instance.
Health check: `/api/health`.

## On the phone
Open the address in Chrome, sign in, then menu (⋮) → **Add to Home screen**.
The website counts as one of your account's two devices.

## Your files
- **My files** (top of the main menu) uploads, downloads and deletes. To move a project from the PC, upload
  the `.prcl`, its points file and its drawing; they are matched by name.
- Nothing syncs automatically with the Windows app.
- **Backup:** My files → *Download everything*. Do it after each trip, and turn on the host's disk backups.

## DWG drawings: not working yet
DXF drawings work. The container has **no DWG converter**, so a `.dwg` upload shows an error. ODA File
Converter has a Linux version, but its licence must be checked and it has not been tried here.
Until then, save drawings as DXF on the PC before the trip.

## Hosting cost (looked up 31 December 2026, check before buying)
| Host | Server | Disk | Source |
|---|---|---|---|
| Render | Starter, $7/month (512 MB) | $0.25 per GB per month | https://render.com/pricing |
| Railway | Hobby, $5/month including $5 of usage | $0.15 per GB per month | https://railway.com/pricing |
| Fly.io | about $4 to $4.50/month (512 MB), sources differ | $0.15 per GB per month | https://fly.io/docs/about/pricing/ |

A 1 GB disk is plenty to start. Render is the simplest of the three to set up.

## What has been checked
Checked automatically in a browser at widths 320 to 900 px: sign-in screen, main menu, settings, data files,
assistant, licence and admin screens fit; loading points, computing an area, saving, reopening, PDF export;
finger tap, drag and pinch on the calculator map; opening a DXF, selecting and reviewing a parcel; folding
width changes keep the work in progress.

**Not checked yet:** sign-in against the real Firebase, admin actions, password reset, curves, parcel edit
mode with undo/redo, saved versions, error calculations, archive export, the assistant's answers, DWG, and
a real phone (including the Z Fold).
