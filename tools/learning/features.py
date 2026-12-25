def tensor(image):
    import numpy as np
    from PIL import Image

    pixels = image.convert("L").resize((112, 32), Image.Resampling.BILINEAR)
    return (1 - np.asarray(pixels, dtype=np.float32) / 255)[:, :, None]
