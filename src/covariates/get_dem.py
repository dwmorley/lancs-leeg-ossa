"""Fetch Copernicus DEM tiles and sample elevations at lon/lat points."""

import threading

import numpy as np
import planetary_computer
import pystac_client
import rasterio
from pyproj import Transformer
from rasterio.transform import rowcol

from src.utils.bounding_box import BoundingBox

STAC_URL = "https://planetarycomputer.microsoft.com/api/stac/v1"

# Shared by calls in this process; limits simultaneous remote raster reads.
_remote_file_semaphore = threading.Semaphore(3)


def get_dem_points(
    bbox: BoundingBox,
    xs: np.ndarray,
    ys: np.ndarray,
    res: int = 30,
) -> np.ndarray:
    """Sample Copernicus DEM at longitude/latitude coordinates.

    Parameters
    ----------
    bbox : BoundingBox
        Search extent in EPSG:4326. It should cover the sample points.
    xs : np.ndarray
        One-dimensional array of longitudes in EPSG:4326.
    ys : np.ndarray
        One-dimensional array of latitudes in EPSG:4326, matching xs.
    res : int, optional
        DEM resolution in metres: 30 or 90 (default: 30).

    Returns
    -------
    np.ndarray
        Elevations in metres, in the same order as the input points.
        Missing coverage, masked pixels and invalid coordinates remain NaN.
        Where tiles overlap, the first finite sample is retained.

    Notes
    -----
    STAC metadata is fetched without automatic signing. Only each tile's
    "data" asset URL is signed, immediately before the raster is opened.
    Network, signing and raster-read errors propagate to the caller.
    """
    if not isinstance(res, (int, np.integer)) or res not in (30, 90):
        raise ValueError("res must be 30 or 90 metres.")

    xs = np.asarray(xs, dtype=np.float64)
    ys = np.asarray(ys, dtype=np.float64)

    if xs.ndim != 1 or ys.ndim != 1 or xs.shape != ys.shape:
        raise ValueError("xs and ys must be one-dimensional arrays of equal length.")

    values = np.full(xs.shape, np.nan, dtype=np.float64)
    valid_coords = (
        np.isfinite(xs) & np.isfinite(ys) & (xs >= -180) & (xs <= 180) & (ys >= -90) & (ys <= 90)
    )

    if not valid_coords.any():
        return values

    # Metadata discovery does not need SAS tokens.
    catalog = pystac_client.Client.open(STAC_URL)
    search = catalog.search(
        collections=[f"cop-dem-glo-{res}"],
        bbox=bbox.to_list(),
    )

    for item in search.items():
        # Later tiles only need to fill points that still have no value.
        point_indices = np.flatnonzero(valid_coords & np.isnan(values))

        if point_indices.size == 0:
            break

        asset = item.assets.get("data")
        if asset is None:
            raise KeyError(f"DEM item {item.id!r} has no 'data' asset.")

        with _remote_file_semaphore:
            # Keep the original URL unsigned; sign only the raster we use.
            href = planetary_computer.sign(asset.href)

            with rasterio.open(href) as src:
                if src.crs is None:
                    raise ValueError(f"DEM item {item.id!r} has no raster CRS.")

                transformer = Transformer.from_crs("EPSG:4326", src.crs, always_xy=True)
                tile_xs, tile_ys = transformer.transform(xs[point_indices], ys[point_indices])
                tile_xs = np.asarray(tile_xs, dtype=np.float64)
                tile_ys = np.asarray(tile_ys, dtype=np.float64)

                finite = np.isfinite(tile_xs) & np.isfinite(tile_ys)
                point_indices = point_indices[finite]
                tile_xs = tile_xs[finite]
                tile_ys = tile_ys[finite]

                if point_indices.size == 0:
                    continue

                # Pixel indices handle tile edges, including rotated grids.
                rows, cols = rowcol(src.transform, tile_xs, tile_ys)
                rows = np.asarray(rows)
                cols = np.asarray(cols)
                in_tile = (rows >= 0) & (rows < src.height) & (cols >= 0) & (cols < src.width)

                if not in_tile.any():
                    continue

                point_indices = point_indices[in_tile]
                coords = zip(tile_xs[in_tile], tile_ys[in_tile])

                # Preserve the dataset's nodata/mask information, including
                # integer nodata values, while returning floating-point NaNs.
                samples = np.ma.vstack(list(src.sample(coords, indexes=1, masked=True)))
                sampled = samples.astype(np.float64).filled(np.nan)[:, 0]

                finite_samples = np.isfinite(sampled)
                values[point_indices[finite_samples]] = sampled[finite_samples]

        if np.all(np.isfinite(values[valid_coords])):
            break

    return values
