# AirTrace - Invisible Pollution Source Tracker

## Run locally
    pip install -r requirements.txt
    uvicorn server:app --reload
Open http://127.0.0.1:8000

## Optional keys (set as environment variables)
- FIRMS_MAP_KEY: free key from https://firms.modaps.eosdis.nasa.gov/api/map_key/ (fire spots)
- CDSE_CLIENT_ID / CDSE_CLIENT_SECRET: free account at https://dataspace.copernicus.eu ->
  User settings -> OAuth clients (Sentinel-5P NO2)
Without keys the app still works with wind, air model and OpenStreetMap sources.

## Publish free on Render.com
1. Push this folder to a GitHub repo.
2. Render -> New Web Service -> pick the repo.
3. Build: pip install -r requirements.txt
   Start: uvicorn server:app --host 0.0.0.0 --port $PORT
4. Add the environment variables above, deploy, share the URL.
