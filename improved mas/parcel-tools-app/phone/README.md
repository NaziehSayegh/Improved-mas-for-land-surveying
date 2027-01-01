# Parcel Tools on an Android phone (no computer, no server, free)

The app runs on the phone itself, inside the free app **Termux**, and you use it in Chrome.

## Set up (once, on Wi-Fi, about 30 minutes)
1. Install **Termux** from https://f-droid.org/packages/com.termux/ (the Play Store version is different).
2. Download `parcel-tools-phone.zip` to the phone (it lands in **Downloads**).
3. Open Termux and run these one at a time. The first asks for access to your files: tap **Allow**.

```bash
termux-setup-storage
```

```bash
pkg install -y unzip && unzip -o ~/storage/downloads/parcel-tools-phone.zip -d ~
```

```bash
bash ~/parcel-tools/setup.sh
```

4. Phone Settings → Apps → Termux → Battery → **Unrestricted**.

## Every day
Open Termux, type `parcel`, press Enter. The app opens in Chrome. Keep Termux running in the background.
In Chrome: menu (⋮) → **Add to Home screen**.

## Your files
They are stored on the phone, inside Termux. **Uninstalling Termux deletes them.**
After each job: main menu → **My files** → *Download everything*.
To bring a project from the PC, upload its `.prcl`, points file and drawing in **My files**.

## Limits
- Signing in needs internet.
- DWG drawings do not open; save them as DXF on the PC first.
- The phone counts as one of your account's two devices.
- Some admin panel actions need the Windows app.

## Updating
Download the new zip, run the `unzip` line and `setup.sh` again. Your projects are kept.

## Making the zip (for the developer)
`bash phone/make-zip.sh <folder>`
