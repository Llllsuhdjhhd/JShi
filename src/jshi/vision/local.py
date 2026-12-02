from io import BytesIO


class ChangeDetector:
    """Cheap pixel-change baseline, never claims object semantics."""
    def __init__(self):
        self.previous = None

    @staticmethod
    def view_changes(previous, current):
        """Measure broad, local and ordinary luminance changes in one difference."""
        from PIL import ImageChops, ImageStat
        r, g, b, luminance = ImageChops.difference(previous, current).split()
        histogram = ImageChops.lighter(ImageChops.lighter(r, g), b).histogram()
        pixels = current.width * current.height
        return (sum(histogram[64:]) >= .55 * pixels, sum(histogram[32:]) >= .01 * pixels,
                ImageStat.Stat(luminance).mean[0] > .10 * 255)

    def detect(self, data):
        from PIL import Image, ImageChops, ImageStat
        with Image.open(BytesIO(data)) as im:
            small = im.convert('L').resize((64, 64))
        change = 1.0 if self.previous is None else ImageStat.Stat(ImageChops.difference(small, self.previous)).mean[0] / 255
        changed = change > .10
        if self.previous is None or changed:
            self.previous = small
        return [], changed


class YoloDetector:
    def __init__(self, weights):
        from ultralytics import YOLO
        self.model = YOLO(weights)
        self.previous = None
        self.raw_classes = ()
        self.raw_person_count = 0
        # ByteTrack can withhold a new track until the next sample. Capture
        # the detector's class counts before its tracker filters this result.
        self.model.add_callback('on_predict_postprocess_end', self._record_classes)

    def _record_classes(self, predictor):
        boxes = predictor.results[0].boxes
        self.raw_classes = tuple(sorted(boxes.cls[boxes.conf >= .5].int().tolist()))
        self.raw_person_count = sum(predictor.results[0].names[cls] == 'person' for cls in self.raw_classes)

    def detect(self, data):
        from PIL import Image
        with Image.open(BytesIO(data)) as im:
            result = self.model.track(im.convert('RGB'), persist=True, verbose=False, tracker='bytetrack.yaml', device='cpu')[0]
        detections = []
        for box in result.boxes:
            cls = int(box.cls[0])
            xy = [round(float(v), 3) for v in box.xyxyn[0]]
            detections.append({"class": result.names[cls], "box": xy,
                "confidence": round(float(box.conf[0]), 3),
                "track": int(box.id[0]) if box.id is not None else None})
        # Object-class counts and rough position changes are signals, not scene descriptions.
        tracks = sorted((d['class'], d['track'] or 0, *(round(v * 5) for v in d['box'])) for d in detections)
        signature = (self.raw_classes, tracks)
        changed = self.previous is not None and signature != self.previous
        self.previous = signature
        return detections, changed
