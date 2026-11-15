# Radar Deployment Explorer

Find a single-radar location using HRRR composite reflectivity, then review nearby deployment sites on an imagery basemap.

## Use the app

1. **Load a forecast.** Zoom to the study region, choose the forecast lead, and select **Load HRRR for this map**. The app shows the initialization and valid times in UTC.
2. **Draw the search area.** Use the map's polygon or rectangle tool. Draw inside the loaded forecast extent.
3. **Run BTST.** Set the radar range, reflectivity threshold and tolerance, then select **Optimize radar location**. BTST searches the continuous drawn geometry. The search has no separate area cap and does not load site-screening data. The forecast extent and solver time still apply.
4. **Screen nearby sites.** Set the **Search radius** around the BTST point (0.25–15 km, default 3 km) and the maximum distance to an eligible mapped road. Select **Screen nearby sites**. Screening uses the part of the search circle inside your drawing. Green shading marks screened land, and up to five markers represent distinct feasible patches near the BTST point. Try a smaller radius if the screening window contains too much data to process.
5. **Inspect a site.** Open **Street View · NW** in the sidebar or the marker popup. Google Maps opens the nearest available panorama at a heading of 315°. The camera may be on a nearby road, and coverage varies. Use the map's layer control to switch between imagery and streets or hide HRRR reflectivity.
6. **Export the result.** The GeoJSON contains the BTST point, its coverage circle and the drawn area. After screening, it also includes the search window, screened land, candidate points and their Street View links.

## Methods and data

BTST maximizes the sum of positive HRRR composite reflectivity at native grid-cell centers within radar range, subject to the user-selected minimum reflectivity. The map resamples HRRR only for display. Covered demand is the share of eligible reflectivity weight in the loaded extent. The bound gap describes uncertainty in the projected optimization, and a time-limited run returns its incumbent and bound.

Local screening combines OpenStreetMap and ESA WorldCover 2021 v200 on a 10 m grid. It excludes buildings, tree cover, water, wetlands, developed land, and cells with missing land-cover coverage. A 500 m sector extends southeast, south and southwest from buildings and trees (bearings 135°–225°). Grid cells round exclusions outward. The local screening window, including its margin, has a 1,000 km² bounding-box cap. The site markers are ranked by distance to the BTST point and have no separate coverage optimization. Check road access, ground conditions and deployment permission before field use.

Sources: [NOAA/NCEP HRRR](https://nomads.ncep.noaa.gov/), [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), [ESA WorldCover 2021 v200](https://doi.org/10.5281/zenodo.7254221), and [Esri World Imagery](https://www.arcgis.com/home/item.html?id=10df2279f9684e4a9f6a7f08febac2a9). Imagery and Google Street View are for visual inspection.

## Deploy a new copy from GitHub

1. Create a GitHub repository and extract the ZIP. Upload the extracted files and folders to the repository root. Keep `Dockerfile`, `app.py` and `requirements.txt` at the root and preserve the `assets/` folder.
2. In Render, choose **New → Web Service → Git Provider** and connect the repository. For a private repository, grant the Render GitHub integration access to it.
3. Select the branch (usually `main`), use **Docker**, and choose the **Free** instance type. Leave the root directory blank and use `./Dockerfile`. Set the health check path to `/healthz`.
4. Create the service. Once it shows **Live**, open its `onrender.com` URL and run a small forecast, BTST search, and site review. Later commits deploy automatically if auto-deploy is enabled. Otherwise use **Manual Deploy → Deploy latest commit**.

No imagery or Street View API key is needed. For local Docker testing:

```bash
docker build -t radar-deployment-explorer .
docker run --rm -p 8050:8050 radar-deployment-explorer
```

Open http://localhost:8050.
