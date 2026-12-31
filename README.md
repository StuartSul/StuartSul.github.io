# StuartSul.github.io

Source code for `StuartSul.github.io` (`stuartsul.com`).

## Develop

First, do a one-time setup with Python 3.10+:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Then run the following every time:

```bash
source .venv/bin/activate
python build.py --serve
```

Open http://localhost:4000 to preview the website.

## Build

```bash
source .venv/bin/activate
python build.py
```

Final artifact is at `dist/`.

## Deploy

```bash
git push origin main
```

GitHub Actions builds and deploys to the `public` branch.
