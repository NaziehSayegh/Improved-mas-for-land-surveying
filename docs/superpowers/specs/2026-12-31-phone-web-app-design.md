# Parcel Tools on the phone: design

Status: waiting for approval.

## Intent
Use Parcel Tools on a phone during trips, with no laptop or PC. The owner always has internet.
It must have everything the desktop app has, and fit any phone, especially a Galaxy Z Fold 8
(folded and open).

## Goals
- Same features on the phone as on the desktop (checklist below).
- Layouts that work from a narrow folded screen to an unfolded, near-square one, and that keep
  the current work when the phone is folded or unfolded.
- Touch control of every drawing: pinch to zoom, drag to pan, tap to select, and a clear way to
  place or move a corner precisely with a finger.
- Installable from the browser to the home screen.

## Non-goals
- Working with no internet.
- Automatic two-way sync with the Windows app. Projects move by upload and download.
- A Play Store app.

## Anti-goals
- A feature quietly missing or behaving differently on the phone.
- A different calculation result from the desktop for the same input.
- Breaking the Windows app that customers use.

## Approaches
1. **Private website** (chosen). The existing React screens and Python backend run on a server.
   Nothing at home has to stay on. Costs hosting.
2. **Home PC reached from the phone.** No hosting fee, but the PC must stay on for the whole trip.
3. **Everything inside the phone.** No server, but the Python engine and DWG conversion would have
   to be ported. Much more work and risk, and offline use is not needed.

The owner left the choice open ("a website or an app"), as long as it works on the phone and has
everything, so approach 1 is the builder's choice.

## Design
- **One codebase.** The website is a second way to run the same app. Calculations are not copied
  or rewritten. The Windows build keeps its current behaviour.
- **Access.** Only the owner can use the website. They sign in with their existing account; every
  other account is refused, and sign-up is off. HTTPS only.
- **Server safety.** The backend currently trusts file paths because it runs on the user's own PC.
  In web mode every read and write stays inside one workspace folder, computer-wide file search is
  limited to that folder, and debug endpoints are off.
- **Files.** Windows open/save dialogs are replaced by an in-app file picker over the workspace,
  with "upload from phone" and "download/share". PDF and other exports download to the phone.
  A project can be uploaded with its points file and drawing, and the links between them repaired.
- **Storage.** A persistent disk on the server, backed up daily, plus "download everything".
- **Licence and devices.** The server counts as one device on the account. The desktop auto-updater
  and installer do not apply; the website is updated by deploying.
- **Screens.** Every page and dialog gets a narrow layout (panels become tabs or bottom sheets,
  tables stay readable) and a wide one for the open Fold. Hover-only and right-click-free
  equivalents are provided for anything that needs a mouse or keyboard (undo, redo, Esc, F1).

## Feature checklist
Sign-in and password reset; main menu and recent files; area calculator (points file, parcels,
curves, edit mode, undo/redo, saved parcels and versions, error calculations, batch areas); CAD
import (DXF and DWG, layers, label matching, curve editing, review, ordering, reload); data files
(view and edit points); plotting; work mode settings; assistant; save/load projects; PDF export;
compressed archive export; admin panel.

## Risks and open points
- **DWG files.** On the PC they are converted by AutoCAD or ODA File Converter. The server has no
  AutoCAD, so it needs the Linux ODA File Converter (or another converter if its terms do not
  allow this use). Check this first, with one of the owner's real drawings.
- **Hosting.** Needs an account and payment method that only the owner can create. Compare current
  prices before choosing; the server is packaged as a container so it is not tied to one provider.
- **Device testing.** Layouts are tested in an emulated browser. Fold behaviour and touch need a
  check on the real phone.

## Done when
Each checklist item has been run at folded, ordinary-phone and unfolded widths; the existing tests
pass; results match the desktop for the same input; a stranger cannot sign in or reach any file.

## Left to the builder
Layout details, the file picker's look, the hosting shortlist, and the order of the work (DWG
check first, then server safety, then screens).
