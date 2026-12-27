"""Run in CI right after `pip install`, before building: stops the build if a library the app needs is missing or
lost something we use (2026-12-05: OpenCV 5 dropped CascadeClassifier and every clip of v0.1.5 failed)."""
import importlib
import sys

problems = []
for mod in ("yt_dlp", "pytchat", "faster_whisper", "ctranslate2", "av", "numpy", "cv2", "onnxruntime", "opencc",
            "PIL.Image", "flask", "waitress", "webview", "httpx", "pystray"):
    try:
        importlib.import_module(mod)
    except Exception as e:
        problems.append(f"{mod}: {e}")

try:
    import cv2
    for name in ("CascadeClassifier", "FaceDetectorYN", "dnn_TextDetectionModel_DB", "createCLAHE", "GaussianBlur",
                 "cvtColor", "resize", "warpPerspective", "getPerspectiveTransform", "equalizeHist", "threshold",
                 "putText", "polylines", "imwrite", "setNumThreads"):
        if not hasattr(cv2, name):
            problems.append(f"cv2.{name} is missing (OpenCV {cv2.__version__})")
    for name in ("blobFromImage", "readNet"):
        if not hasattr(cv2.dnn, name):
            problems.append(f"cv2.dnn.{name} is missing (OpenCV {cv2.__version__})")
    print("OpenCV", cv2.__version__)
except Exception as e:
    problems.append(f"cv2 check: {e}")

if problems:
    print("Dependency check FAILED:\n  " + "\n  ".join(problems))
    sys.exit(1)
print("Dependency check OK")
