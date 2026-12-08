# LoonSafe Bridge - NOT YET DONE ( IN DEVELOPMENT )

The website’s main page shows only the latest earthquake time and magnitude. **Magnitude** here is the percentage of changed camera pixels when a shake is detected. A webcam cannot measure Richter magnitude, so this camera movement estimate is not represented as a seismic reading.

The laptop runs one local Python file, `bridge-backend/bridge_system.py`. It watches the built-in webcam and controls the Arduino COM port. The website uses JavaScript to display the latest reading and sync it to Supabase. Supabase cannot access the laptop webcam or a USB/Bluetooth COM port, so it does not replace the local Python hardware process.

## Files

```text
frontend/                       Website
  index.html
  style.css
  script.js
  package.json                  Yarn dev/start commands
  serve.mjs                     Dependency-free local static server
  supabase-config.js            Supabase URL and publishable key
  assets/bridge-mark.svg
bridge-backend/
  bridge_system.py              The only Python source file
  requirements.txt
arduino/
  loonsafe_bridge.ino           Copy of the sketch provided by the user
vercel.json
```

## 1. Set up and run locally (Windows)

Use two PowerShell windows: one for Python and one for the website. Install Python and Node.js with Yarn first.

### One-time Python setup

From the project root:

```powershell
cd .\bridge-backend
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### Start Python and laptop shake detection

In the first PowerShell window, from `bridge-backend`:

```powershell
.\.venv\Scripts\python.exe bridge_system.py
```

`bridge_system.py` starts OpenCV camera detection automatically and prints an access token. Keep this terminal open. The service listens at `http://127.0.0.1:8765`.

The Arduino COM port can be selected later in the website’s Controller page. To connect it automatically at Python startup, set the port first (replace `COM4` with the Uno port):

```powershell
$env:LOONSAFE_SERIAL_PORT = "COM4"
.\.venv\Scripts\python.exe bridge_system.py
```

For an HC-05 paired SPP port, set `$env:LOONSAFE_SERIAL_MODE = "bluetooth"` before running Python. USB Serial is the default. Both use 9600 baud. Close Arduino Serial Monitor before opening the USB port in Python.

### Start the website

In a second PowerShell window, from the project root:

```powershell
cd .\frontend
yarn install
yarn dev
```

Open the URL printed by Yarn, normally `http://127.0.0.1:5500`. The website uses a dependency-free Node static server. `yarn start` also works.

### Connect the page to the hardware

Open the website’s **Controller** page. Enter `http://127.0.0.1:8765` and the access token printed by Python, then select or scan for the Arduino COM port and connect. The webcam detector is already running while Python remains open.

## 2. Configure Supabase

In `frontend/supabase-config.js`, enter the **Project URL** and **publishable key** from your Supabase project. The publishable key is designed for client apps when Row Level Security is enabled. Never put a service-role or secret key in this file. See [Supabase’s frontend security guidance](https://supabase.com/docs/guides/database/secure-data).

Create the table and its limited public policies in the Supabase SQL Editor:

```sql
create table public.earthquake_events (
  event_id uuid primary key,
  detected_at timestamptz not null,
  magnitude numeric not null check (magnitude >= 0 and magnitude <= 100)
);

alter table public.earthquake_events enable row level security;
grant select, insert on public.earthquake_events to anon;

create policy "read earthquake records"
on public.earthquake_events for select to anon
using (true);

create policy "insert camera movement records"
on public.earthquake_events for insert to anon
with check (magnitude >= 0 and magnitude <= 100);
```

The frontend reads the newest row and writes a row when the local detector reports a shake. It uses the Python event ID to avoid duplicate rows. Keep the website open while monitoring to sync events to Supabase. The table displays only event time and the camera movement score.

## 3. Connect and control the Arduino

Open the website’s **Controller** page, enter the Python service URL (`http://127.0.0.1:8765`) and token, then connect the Arduino COM port. The controls send:

- Open: `F`
- Close: `B`
- Stop: `S`

The provided sketch maps `L` and `R` to backward movement. The website never sends `L` or `R`.

When OpenCV detects a laptop shake, Python sends `B` once for that shake. It never sends an automatic `F`; reopening is a manual action from the Controller page. After the camera becomes still, detection re-arms for a later shake. The Arduino sketch stops its motors after its existing two-second movement timeout, so the software cannot verify the bridge’s physical position.

## Deploy the website

Deploy the repository root to Vercel. It serves the static files under `frontend/`; no Python runs on Vercel. Set `LOONSAFE_ALLOWED_ORIGINS` on the laptop to the exact deployed website origin, such as `https://your-project.vercel.app`, then restart `bridge_system.py`. Keep the local hardware service private; for remote access, use a private authenticated HTTPS tunnel rather than a public port forward.

This is a camera movement demonstration, not a calibrated earthquake detector or seismic magnitude instrument. Laptop bumps, camera movement, lighting, and autofocus can affect the score.
