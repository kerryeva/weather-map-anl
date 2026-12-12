"""Normalize the NOAA grid to the renderer's south-to-north F32 format."""

from hashlib import sha256
import eccodes as ec
import numpy as np

# GRIB2 discipline 0: category, number, source unit, output unit, multiplier, offset
PARAMS = {
    "CAPE": (7, 6, "J kg**-1", "J/kg", 1, 0),
    "CIN": (7, 7, "J kg**-1", "J/kg", 1, 0),
    "PWAT": (1, 3, "kg m**-2", "kg/m²", 1, 0),
    "PRES": (3, 0, "Pa", "hPa", 0.01, 0),
    "PRMSL": (3, 1, "Pa", "hPa", 0.01, 0),
    "HGT": (3, 5, "gpm", "gpm", 1, 0),
    "TMP": (0, 0, "K", "°C", 1, -273.15),
    "DPT": (0, 6, "K", "°C", 1, -273.15),
    "RH": (1, 1, "%", "%", 1, 0),
    "UGRD": (2, 2, "m s**-1", "m/s", 1, 0),
    "VGRD": (2, 3, "m s**-1", "m/s", 1, 0),
}
FIXED_LEVELS = {
    "mean sea level": "meanSea",
    "surface": "surface",
    "tropopause": "tropopause",
    "max wind": "maxWind",
    "entire atmosphere (considered as a single layer)": "atmosphereSingleLayer",
    "0C isotherm": "isothermZero",
    "highest tropospheric freezing level": "highestTroposphericFreezing",
}
GRID = dict(
    Ni=1440,
    Nj=721,
    gridType="regular_ll",
    scanningMode=0,
    iDirectionIncrementInDegrees=0.25,
    jDirectionIncrementInDegrees=0.25,
    longitudeOfFirstGridPointInDegrees=0,
    longitudeOfLastGridPointInDegrees=359.75,
    latitudeOfFirstGridPointInDegrees=90,
    latitudeOfLastGridPointInDegrees=-90,
)


def expected(cycle, selector):
    field, level = selector
    cat, num, unit, *_ = PARAMS[field]
    date, hour = int(cycle[:8]), int(cycle[8:]) * 100
    if level in FIXED_LEVELS:
        kind, value = FIXED_LEVELS[level], 0
    elif level.endswith(" mb"):
        kind, value = "isobaricInhPa", int(level.split()[0])
    elif level.endswith(" m above ground"):
        kind, value = "heightAboveGround", int(level.split()[0])
    else:
        raise ValueError(level)
    keys = dict(
        GRID,
        dataDate=date,
        dataTime=hour,
        validityDate=date,
        validityTime=hour,
        stepType="instant",
        endStep=0,
        discipline=0,
        parameterCategory=cat,
        parameterNumber=num,
        units=unit,
        typeOfLevel=kind,
        level=value,
    )
    if field in ("UGRD", "VGRD"):
        keys["uvRelativeToGrid"] = 0
    return keys


def normalize(values, field):
    if values.size != 1440 * 721 or not np.isfinite(values).all():
        raise ValueError("网格不完整或存在缺测")
    *_, factor, offset = PARAMS[field]
    grid = values.reshape(721, 1440)[::-1]
    return np.roll(grid * factor + offset, 720, axis=1).astype("<f4")


def decode(message, cycle, selector, target, source):
    field = selector[0]
    keys = expected(cycle, selector)
    keys["typeOfGeneratingProcess"] = {"anl": 0, "f000": 2}[source]
    g = ec.codes_new_from_message(message)
    try:
        for name, value in keys.items():
            actual = ec.codes_get(g, name)
            if actual != value:
                raise ValueError(f"{selector} {name}: {actual!r} != {value!r}")
        # No terrain masking in this experiment. Never treat real gaps as zero.
        if ec.codes_get(g, "numberOfMissing"):
            raise ValueError(f"{selector}: 源场有缺测，停止该字段")
        if ec.codes_get(g, "totalLength") != len(message):
            raise ValueError("不支持的多子消息，拒绝误读")
        grid = normalize(ec.codes_get_values(g), field)
        grid.tofile(target)
        return dict(
            keys,
            field=field,
            packingType=ec.codes_get(g, "packingType"),
            binaryScaleFactor=ec.codes_get(g, "binaryScaleFactor"),
            decimalScaleFactor=ec.codes_get(g, "decimalScaleFactor"),
            unit=PARAMS[field][3],
            bytes=len(message),
            sha256=sha256(message).hexdigest(),
            f32_sha256=sha256(grid.tobytes()).hexdigest(),
            f32_bytes=grid.nbytes,
            minimum=float(grid.min()),
            maximum=float(grid.max()),
        )
    finally:
        ec.codes_release(g)
