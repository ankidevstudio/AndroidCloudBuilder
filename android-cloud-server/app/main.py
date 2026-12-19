import asyncio
import json
import os
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from collections import deque
from pathlib import Path, PurePosixPath
from typing import Optional

import boto3
from botocore.config import Config
from fastapi import FastAPI, File, Header, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

APP_NAME = "Android Cloud Builder"
API_TOKEN = os.environ.get("ACB_API_TOKEN", "")
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(100 * 1024 * 1024)))
MAX_EXTRACTED_BYTES = int(os.environ.get("MAX_EXTRACTED_BYTES", str(500 * 1024 * 1024)))
BUILD_TIMEOUT = int(os.environ.get("BUILD_TIMEOUT_SECONDS", "1800"))
WORK_ROOT = Path(os.environ.get("WORK_ROOT", "/tmp/acb-work"))
WORK_ROOT.mkdir(parents=True, exist_ok=True)

app = FastAPI(title=APP_NAME, version="0.1.0")
jobs = {}
queue = asyncio.Queue()
worker_task = None

def authorized(value: Optional[str]) -> bool:
    return bool(API_TOKEN) and value == f"Bearer {API_TOKEN}"

def require_auth(value: Optional[str]):
    if not authorized(value):
        raise HTTPException(status_code=401, detail="Invalid or missing API token")

def safe_extract(zip_path: Path, destination: Path):
    total = 0
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            name = info.filename
            p = PurePosixPath(name)
            mode = info.external_attr >> 16
            if p.is_absolute() or ".." in p.parts or not p.parts:
                raise ValueError(f"Unsafe ZIP path: {name}")
            if (mode & 0o170000) == 0o120000:
                raise ValueError(f"Symbolic links are not allowed: {name}")
            total += info.file_size
            if total > MAX_EXTRACTED_BYTES:
                raise ValueError("Extracted project exceeds configured size limit")
            if info.file_size and info.compress_size == 0:
                raise ValueError("Invalid ZIP entry")
            if info.compress_size and info.file_size / info.compress_size > 250:
                raise ValueError("Suspicious compression ratio")
            target = (destination / Path(*p.parts)).resolve()
            if destination.resolve() not in target.parents and target != destination.resolve():
                raise ValueError(f"Unsafe ZIP path: {name}")
        archive.extractall(destination)

def find_project_root(folder: Path) -> Path:
    candidates = [folder] + [p for p in folder.iterdir() if p.is_dir()]
    for candidate in candidates:
        if (candidate / "gradlew").is_file() and (
            (candidate / "settings.gradle").exists() or (candidate / "settings.gradle.kts").exists()
        ):
            return candidate
    raise ValueError("Could not find Gradle project root (gradlew + settings.gradle[.kts])")

def storage_client():
    endpoint = os.environ.get("RAILWAY_BUCKET_ENDPOINT")
    access = os.environ.get("RAILWAY_BUCKET_ACCESS_KEY_ID")
    secret = os.environ.get("RAILWAY_BUCKET_SECRET_ACCESS_KEY")
    if not all([endpoint, access, secret]):
        raise RuntimeError("Railway Bucket credentials are not configured")
    return boto3.client(
        "s3", endpoint_url=endpoint,
        aws_access_key_id=access, aws_secret_access_key=secret,
        region_name=os.environ.get("RAILWAY_BUCKET_REGION", "auto"),
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"})
    )

async def emit(job, message, kind="log"):
    entry = {"type": kind, "message": message, "time": time.time()}
    job["logs"].append(entry)
    for subscriber in list(job["subscribers"]):
        try:
            subscriber.put_nowait(entry)
        except asyncio.QueueFull:
            pass

async def run_command(job, cwd: Path, args, env):
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=str(cwd), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    job["process"] = proc
    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            await emit(job, line.decode("utf-8", errors="replace").rstrip())
            if job["cancel_requested"]:
                proc.terminate()
                break
        try:
            await asyncio.wait_for(proc.wait(), timeout=15)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        raise
    finally:
        job["process"] = None
    return proc.returncode

async def build_worker():
    while True:
        job_id = await queue.get()
        job = jobs.get(job_id)
        if not job or job.get("status") == "CANCELLED":
            queue.task_done()
            continue
        job["status"] = "RUNNING"
        await emit(job, "Build started", "status")
        workdir = WORK_ROOT / job_id
        try:
            project = job["project_root"]
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(workdir / ".home"),
                "ANDROID_HOME": os.environ.get("ANDROID_HOME", "/opt/android-sdk"),
                "ANDROID_SDK_ROOT": os.environ.get("ANDROID_SDK_ROOT", "/opt/android-sdk"),
                "JAVA_HOME": os.environ.get("JAVA_HOME", "/usr/lib/jvm/java-17-openjdk-amd64"),
                "GRADLE_USER_HOME": str(workdir / ".gradle"),
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "CI": "true",
                "JAVA_TOOL_OPTIONS": "-Xmx512m -XX:MaxMetaspaceSize=192m -XX:+UseSerialGC",
            }
            Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
            wrapper = str(project / "gradlew")
            base = ["/bin/bash", wrapper, "--no-daemon", "--max-workers=1", "--console=plain"]
            await emit(job, "Inspecting Gradle tasks…")
            rc = await asyncio.wait_for(
                run_command(job, project, base + ["tasks", "--all"], env),
                timeout=min(BUILD_TIMEOUT, 300)
            )
            if job["cancel_requested"]:
                raise asyncio.CancelledError()
            if rc != 0:
                raise RuntimeError("Gradle task discovery failed; see build logs")
            task_text = "\n".join(x["message"] for x in job["logs"])
            requested = job["build_type"]
            wanted = "assembleDebug" if requested == "apk" else "bundleRelease"
            matches = re.findall(r"(?m)^([:\w-]*" + wanted + r")\s+-", task_text)
            if not matches:
                # Gradle task listings can be formatted differently; use standard Android task.
                module = "app"
                settings = (project / "settings.gradle").read_text(errors="ignore") if (project / "settings.gradle").exists() else ""
                settings += (project / "settings.gradle.kts").read_text(errors="ignore") if (project / "settings.gradle.kts").exists() else ""
                included = re.findall(r"""include\s*\(?\s*['"](:[^'"]+)['"]""", settings)
                if included:
                    module = included[0].split(":")[-1]
                task = f":{module}:{wanted}"
            else:
                task = matches[0]
            await emit(job, f"Running {task}")
            rc = await asyncio.wait_for(
                run_command(job, project, base + [task], env),
                timeout=BUILD_TIMEOUT
            )
            if job["cancel_requested"]:
                raise asyncio.CancelledError()
            if rc != 0:
                raise RuntimeError(f"Gradle exited with code {rc}")
            output_dir = project / "app" / "build" / "outputs" / ("apk" if requested == "apk" else "bundle")
            extensions = [".apk"] if requested == "apk" else [".aab"]
            artifacts = [p for p in output_dir.rglob("*") if p.is_file() and p.suffix in extensions] if output_dir.exists() else []
            if not artifacts:
                # Search all module build outputs for non-standard module names.
                artifacts = [p for p in project.rglob("*") if p.is_file() and p.suffix in extensions and "build/outputs" in str(p)]
            if not artifacts:
                raise RuntimeError(f"Build succeeded but no {requested.upper()} artifact was found")
            artifact = max(artifacts, key=lambda p: p.stat().st_mtime)
            bucket = os.environ.get("RAILWAY_BUCKET_NAME")
            if not bucket:
                raise RuntimeError("RAILWAY_BUCKET_NAME is not configured")
            key = f"android-cloud-builder/{job_id}/{artifact.name}"
            await emit(job, "Uploading artifact to Railway Bucket…")
            client = storage_client()
            client.upload_file(str(artifact), bucket, key, ExtraArgs={"ContentType": "application/octet-stream"})
            url = client.generate_presigned_url(
                "get_object", Params={"Bucket": bucket, "Key": key},
                ExpiresIn=int(os.environ.get("ARTIFACT_URL_TTL_SECONDS", "86400"))
            )
            job.update(status="COMPLETED", artifact_name=artifact.name, download_url=url)
            await emit(job, f"Artifact uploaded: {artifact.name}", "status")
        except asyncio.CancelledError:
            job["status"] = "CANCELLED"
            await emit(job, "Build cancelled", "status")
        except asyncio.TimeoutError:
            job["status"] = "FAILED"
            job["error"] = "Build timed out"
            await emit(job, "Build timed out", "error")
        except Exception as exc:
            job["status"] = "FAILED"
            job["error"] = str(exc)
            await emit(job, f"Build failed: {exc}", "error")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
            queue.task_done()

@app.on_event("startup")
async def startup():
    global worker_task
    worker_task = asyncio.create_task(build_worker())

@app.on_event("shutdown")
async def shutdown():
    if worker_task:
        worker_task.cancel()

@app.get("/health")
async def health():
    return {"ok": True, "service": APP_NAME}

@app.post("/v1/builds")
async def create_build(
    project: UploadFile = File(...),
    build_type: str = "apk",
    authorization: Optional[str] = Header(default=None)
):
    require_auth(authorization)
    if build_type not in ("apk", "aab"):
        raise HTTPException(400, "build_type must be apk or aab")
    if not project.filename or not project.filename.lower().endswith(".zip"):
        raise HTTPException(400, "Upload a .zip project archive")
    job_id = uuid.uuid4().hex
    workdir = WORK_ROOT / job_id
    workdir.mkdir(parents=True)
    zip_path = workdir / "project.zip"
    size = 0
    try:
        with zip_path.open("wb") as out:
            while chunk := await project.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "Project ZIP exceeds upload limit")
                out.write(chunk)
        extracted = workdir / "source"
        extracted.mkdir()
        safe_extract(zip_path, extracted)
        zip_path.unlink(missing_ok=True)
        project_root = find_project_root(extracted)
        job = {
            "id": job_id, "status": "QUEUED", "build_type": build_type,
            "project_root": project_root, "created_at": time.time(),
            "logs": deque(maxlen=3000), "subscribers": set(),
            "cancel_requested": False, "process": None,
        }
        jobs[job_id] = job
        await queue.put(job_id)
        return {"build_id": job_id, "status": "QUEUED"}
    except HTTPException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except (zipfile.BadZipFile, ValueError) as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(400, str(exc))
    except Exception as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(400, f"Invalid Android project: {exc}")

@app.get("/v1/builds/{job_id}")
async def get_build(job_id: str, authorization: Optional[str] = Header(default=None)):
    require_auth(authorization)
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Build not found (server state is in-memory)")
    return {k: job.get(k) for k in ("id", "status", "build_type", "created_at", "error", "artifact_name", "download_url")}

@app.get("/v1/builds/{job_id}/logs")
async def get_logs(job_id: str, since: int = 0, authorization: Optional[str] = Header(default=None)):
    require_auth(authorization)
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Build not found")
    logs = list(job["logs"])
    return {"logs": logs[since:], "next": len(logs)}

@app.post("/v1/builds/{job_id}/cancel")
async def cancel_build(job_id: str, authorization: Optional[str] = Header(default=None)):
    require_auth(authorization)
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Build not found")
    if job["status"] in ("COMPLETED", "FAILED", "CANCELLED"):
        return {"status": job["status"]}
    job["cancel_requested"] = True
    proc = job.get("process")
    if proc and proc.returncode is None:
        proc.terminate()
    elif job["status"] == "QUEUED":
        job["status"] = "CANCELLED"
        await emit(job, "Build cancelled before start", "status")
    return {"status": "CANCEL_REQUESTED"}

@app.websocket("/v1/ws/builds/{job_id}")
async def build_socket(websocket: WebSocket, job_id: str, token: str, since: int = 0):
    if not authorized(f"Bearer {token}"):
        await websocket.close(code=4401)
        return
    job = jobs.get(job_id)
    if not job:
        await websocket.close(code=4404)
        return
    await websocket.accept()
    subscriber = asyncio.Queue(maxsize=500)
    job["subscribers"].add(subscriber)
    try:
        history = list(job["logs"])
        for item in history[since:]:
            await websocket.send_json(item)
        if job["status"] in ("COMPLETED", "FAILED", "CANCELLED"):
            return
        while True:
            item = await subscriber.get()
            await websocket.send_json(item)
            if job["status"] in ("COMPLETED", "FAILED", "CANCELLED") and subscriber.empty():
                break
    except WebSocketDisconnect:
        pass
    finally:
        job["subscribers"].discard(subscriber)
