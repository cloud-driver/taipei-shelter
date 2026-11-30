#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
base=https://data.taipei/api/frontstage/tpeod/dataset/resource.download
curl -fsSL --max-time 240 "$base?rid=c8f5b53d-ef3d-4321-ae8e-58cd2a5ee73c" -o ages.full
curl -fsSL --max-time 60 "$base?rid=145e30da-58f3-45db-a125-8adc3fde2620" -o city.zip
curl -fsSL --max-time 60 "$base?rid=9681db4c-fb1b-4a23-9013-e74483b6b046" -o districts.csv
sha256sum ages.full city.zip districts.csv
unzip -oqq city.zip -d shp
rm -f geometry.csv geometry_wgs84.geojson
ogr2ogr -f CSV geometry.csv shp/G97_A_CAVLGE_P.shp -dialect SQLite -sql 'SELECT CPTVID, SECT_NAME, LIE_NAME, ST_Area(geometry) AS area_m2, ST_IsValid(geometry) AS valid FROM G97_A_CAVLGE_P'
ogr2ogr -f GeoJSON geometry_wgs84.geojson shp/G97_A_CAVLGE_P.shp -select CPTVID -t_srs EPSG:4326 -lco RFC7946=YES
python3 audit.py
