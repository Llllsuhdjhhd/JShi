"""Install the local OpenCV face models used by the Mac launcher."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

MODELS = {
    'face_detection_yunet_2023mar': '8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4',
    'face_recognition_sface_2021dec': '0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79',
}


def install():
    probe = 'import cv2; assert hasattr(cv2,"FaceDetectorYN") and hasattr(cv2,"FaceRecognizerSF")'
    if subprocess.run([sys.executable, '-c', probe]).returncode:
        if subprocess.run([sys.executable, '-m', 'pip', '--version'], capture_output=True).returncode:
            subprocess.run([sys.executable, '-m', 'ensurepip'], check=True)
        subprocess.run([sys.executable, '-m', 'pip', 'install', 'opencv-python-headless>=4.10,<5'], check=True)
        subprocess.run([sys.executable, '-c', probe], check=True)
    root = Path.home() / 'local-ai/vision'
    root.mkdir(parents=True, exist_ok=True)
    for name, digest in MODELS.items():
        target = root / (name + '.onnx')
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            continue
        model = name.rsplit('_', 1)[0]
        url = f'https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/{model}/{target.name}'
        with NamedTemporaryFile(dir=root, delete=False) as temp:
            path = Path(temp.name)
        try:
            with urlopen(url, timeout=90) as response, path.open('wb') as output:
                shutil.copyfileobj(response, output)
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError('模型文件校验失败')
            os.replace(path, target)
        finally:
            path.unlink(missing_ok=True)


if __name__ == '__main__':
    install()
