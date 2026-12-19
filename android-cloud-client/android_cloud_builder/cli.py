import json
import os
import sys
import time
import zipfile
from pathlib import Path

import httpx
import typer
import websockets
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

app = typer.Typer(no_args_is_help=True, help="Build Android APK/AAB files on Android Cloud Builder.")
console = Console()
CONFIG_DIR = Path.home() / ".config" / "android-cloud-builder"
CONFIG_FILE = CONFIG_DIR / "config.json"

def config():
    if not CONFIG_FILE.exists():
        raise typer.BadParameter("Not logged in. Run: acb login")
    return json.loads(CONFIG_FILE.read_text())

def headers(cfg):
    return {"Authorization": f"Bearer {cfg['token']}"}

def make_zip(project: Path, destination: Path):
    project = project.resolve()
    if not project.is_dir():
        raise typer.BadParameter(f"Not a directory: {project}")
    if not (project / "gradlew").is_file():
        raise typer.BadParameter("Project root must contain gradlew")
    excludes = {".git", ".gradle", "build", ".idea", ".kotlin", "__pycache__", ".venv"}
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for path in project.rglob("*"):
            if not path.is_file() or any(part in excludes for part in path.relative_to(project).parts):
                continue
            if path.is_symlink():
                continue
            z.write(path, path.relative_to(project).as_posix())

@app.command()
def login(url: str = typer.Option(..., prompt="Railway server URL", help="Example: https://your-service.up.railway.app"),
          token: str = typer.Option(..., prompt=True, hide_input=True)):
    """Save server URL and API token locally."""
    url = url.rstrip("/")
    try:
        r = httpx.get(url + "/health", timeout=15)
        r.raise_for_status()
    except Exception as exc:
        raise typer.BadParameter(f"Cannot reach server: {exc}")
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps({"url": url, "token": token}, indent=2))
    CONFIG_FILE.chmod(0o600)
    console.print("[green]Login configuration saved.[/green]")

@app.command()
def build(project: Path = typer.Argument(Path("."), exists=True, file_okay=False),
          output: str = typer.Option("apk", help="apk or aab")):
    """Upload an Android project and follow its real Gradle logs."""
    if output not in ("apk", "aab"):
        raise typer.BadParameter("output must be apk or aab")
    cfg = config()
    temp_zip = Path.home() / f".acb-{int(time.time())}.zip"
    try:
        with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
            task = progress.add_task("Packaging project…", total=None)
            make_zip(project, temp_zip)
            progress.update(task, description=f"ZIP ready ({temp_zip.stat().st_size / 1024 / 1024:.1f} MiB)")
        with temp_zip.open("rb") as stream:
            r = httpx.post(cfg["url"] + f"/v1/builds?build_type={output}",
                           headers=headers(cfg), files={"project": (temp_zip.name, stream, "application/zip")},
                           timeout=180)
        r.raise_for_status()
        job_id = r.json()["build_id"]
        console.print(f"Build ID: [bold cyan]{job_id}[/bold cyan] (queued)")
        follow_logs(cfg, job_id)
        show_status(cfg, job_id)
    except httpx.HTTPError as exc:
        console.print(f"[red]Request failed: {exc}[/red]")
        raise typer.Exit(1)
    finally:
        temp_zip.unlink(missing_ok=True)

def follow_logs(cfg, job_id):
    import asyncio
    async def listen():
        ws_url = cfg["url"].replace("https://", "wss://").replace("http://", "ws://")
        since = 0
        terminal = False
        while not terminal:
            try:
                async with websockets.connect(
                    f"{ws_url}/v1/ws/builds/{job_id}?token={cfg['token']}&since={since}",
                    ping_interval=20, open_timeout=15
                ) as ws:
                    async for raw in ws:
                        item = json.loads(raw)
                        since += 1
                        kind = item.get("type")
                        msg = item.get("message", "")
                        if kind == "error":
                            console.print(f"[red]{msg}[/red]")
                        elif kind == "status":
                            console.print(f"[bold cyan]{msg}[/bold cyan]")
                        else:
                            console.print(msg)
                        if msg in ("Build cancelled",) or msg.startswith("Artifact uploaded:") or msg.startswith("Build failed:") or msg == "Build timed out":
                            terminal = True
                            break
            except Exception as exc:
                if terminal:
                    break
                console.print(f"[yellow]Log connection interrupted ({exc}); reconnecting in 2s…[/yellow]")
                await asyncio.sleep(2)
                status = httpx.get(cfg["url"] + f"/v1/builds/{job_id}", headers=headers(cfg), timeout=20).json()
                if status["status"] in ("COMPLETED", "FAILED", "CANCELLED"):
                    terminal = True
        return
    asyncio.run(listen())

def show_status(cfg, job_id):
    r = httpx.get(cfg["url"] + f"/v1/builds/{job_id}", headers=headers(cfg), timeout=20)
    r.raise_for_status()
    data = r.json()
    table = Table(title="Build result")
    table.add_column("Field")
    table.add_column("Value")
    for key in ("id", "status", "build_type", "artifact_name", "error"):
        if data.get(key) is not None:
            table.add_row(key, str(data[key]))
    console.print(table)
    if data.get("download_url"):
        console.print(f"Download URL: {data['download_url']}")
        console.print(f"Use: acb download {job_id} --output {data.get('artifact_name') or 'app-output'}")

@app.command()
def status(build_id: str):
    """Show build state."""
    show_status(config(), build_id)

@app.command()
def logs(build_id: str, follow: bool = typer.Option(False, "--follow", "-f")):
    """Fetch build logs; optionally follow the WebSocket stream."""
    cfg = config()
    if follow:
        follow_logs(cfg, build_id)
        return
    r = httpx.get(cfg["url"] + f"/v1/builds/{build_id}/logs", headers=headers(cfg), timeout=20)
    r.raise_for_status()
    for item in r.json()["logs"]:
        console.print(item["message"])

@app.command()
def cancel(build_id: str):
    """Cancel a queued or running build."""
    cfg = config()
    r = httpx.post(cfg["url"] + f"/v1/builds/{build_id}/cancel", headers=headers(cfg), timeout=20)
    r.raise_for_status()
    console.print(r.json()["status"])

@app.command()
def download(build_id: str, output: Path = typer.Option(Path("app-output"), "--output", "-o")):
    """Download a completed artifact."""
    cfg = config()
    r = httpx.get(cfg["url"] + f"/v1/builds/{build_id}", headers=headers(cfg), timeout=20)
    r.raise_for_status()
    url = r.json().get("download_url")
    if not url:
        raise typer.BadParameter("Build has no downloadable artifact yet")
    with httpx.stream("GET", url, timeout=300, follow_redirects=True) as response:
        response.raise_for_status()
        with output.open("wb") as f:
            for chunk in response.iter_bytes():
                f.write(chunk)
    console.print(f"[green]Saved:[/green] {output.resolve()}")

if __name__ == "__main__":
    app()
