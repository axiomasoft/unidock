"""Conservative first-pass hypotheses from ruled lines. No field interpretation."""
from PIL import Image


def projection(image):
    return [255-x for x in image.resize((1, image.height), Image.Resampling.BOX).tobytes()]


def skew(image):
    small = image.copy()
    small.thumbnail((1400, 1400))
    def energy(angle):
        rows = projection(small.rotate(angle, fillcolor=255))
        return sum(x*x for x in rows)
    # Require a meaningful gain over the unchanged page. Never extrapolate.
    baseline = energy(0)
    value, angle = max((energy(k/10), k/10) for k in range(-25, 26))
    return angle if value > 1.08 * baseline and abs(angle) < 2.5 else 0


def rules(profile, minimum=60):
    lines = []
    for pos, value in enumerate(profile):
        if value < minimum:
            continue
        if not lines or pos-lines[-1][-1] > 4:
            lines.append([])
        lines[-1].append(pos)
    return [(line[0]+line[-1])//2 for line in lines if line[-1]-line[0] < 16]


def grid(image):
    return rules(projection(image.transpose(Image.Transpose.TRANSPOSE))), rules(projection(image))


def boundary(image, x, top, bottom):
    if bottom-top < 12:
        return None
    # Ignore intersections. A broken or faint separator remains uncertain.
    strip = image.crop((x-3, top+4, x+4, bottom-4))
    profile = projection(strip)
    ratio = sum(v >= 24 for v in profile)/len(profile)
    return True if ratio >= .7 else False if ratio <= .08 else None


def cells(image, xs, ys):
    if not (4 <= len(xs) <= 64 and 4 <= len(ys) <= 256):
        return
    for row, (top, bottom) in enumerate(zip(ys, ys[1:])):
        start = None
        for col, x in enumerate(xs):
            line = boundary(image, x, top, bottom)
            if line is None:
                start = None
            if line:
                if start is not None:
                    yield row, start, col, (xs[start], top, x, bottom)
                start = col


def continuation(left, right):
    if not 4 <= len(left) == len(right) <= 64:
        return False
    def shape(edges):
        return [(x-edges[0])/(edges[-1]-edges[0]) for x in edges]
    return all(abs(a-b) <= .01 for a, b in zip(shape(left), shape(right)))
