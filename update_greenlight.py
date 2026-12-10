# Update Greenlight - double-click this file to run it.
# It downloads the newest greenlight.py from the latest GitHub
# release and puts it in the Desktop "Green light" folder, same
# name, replacing the old one. No dragging, no copy/paste.
# Offline MyCareer / MyCourt only - same as Greenlight itself.

import os
import sys
import urllib.request

URL = ("https://github.com/musealschbach-dotcom/greenlight"
       "/releases/latest/download/greenlight.py")


def find_folder():
    home = os.path.expanduser("~")
    for cand in (os.path.join(home, "OneDrive", "Desktop", "Green light"),
                 os.path.join(home, "Desktop", "Green light")):
        if os.path.isdir(cand):
            return cand
    return None


def version_of(data):
    try:
        text = data.decode("utf-8", "ignore")
    except Exception:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("APP_VERSION"):
            parts = line.split('"')
            if len(parts) >= 2:
                return parts[1]
    return None


def main():
    print("Greenlight updater - getting the newest version...")
    folder = find_folder()
    if folder is None:
        print("Could not find the Green light folder on the Desktop.")
        print("Make sure the folder is called Green light and sits on")
        print("your Desktop, then run this updater again.")
        input("Press Enter to close.")
        return 1
    print("Folder: " + folder)
    try:
        with urllib.request.urlopen(URL, timeout=120) as resp:
            data = resp.read()
    except Exception as err:
        print("Download failed: " + str(err))
        print("Check the internet connection and run this again.")
        input("Press Enter to close.")
        return 1
    if len(data) < 50000 or b"APP_VERSION" not in data:
        print("The downloaded file does not look like Greenlight.")
        print("Nothing was changed. Try again in a bit.")
        input("Press Enter to close.")
        return 1
    new_ver = version_of(data) or "unknown"
    dest = os.path.join(folder, "greenlight.py")
    old_ver = None
    if os.path.exists(dest):
        try:
            with open(dest, "rb") as fh:
                old_ver = version_of(fh.read())
        except Exception:
            old_ver = None
    if old_ver == new_ver:
        print("Already on v" + str(new_ver) + " - nothing to do.")
        input("Press Enter to close.")
        return 0
    dup = os.path.join(folder, "greenlight (1).py")
    if os.path.exists(dup):
        try:
            os.remove(dup)
            print("Removed the old duplicate greenlight (1).py")
        except Exception:
            pass
    with open(dest, "wb") as fh:
        fh.write(data)
    print("Done - Greenlight v" + str(new_ver) + " is now in the folder")
    print("(" + str(len(data)) + " bytes).")
    print("Close Greenlight if it is running, then start it again")
    print("to run the new version.")
    input("Press Enter to close.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
