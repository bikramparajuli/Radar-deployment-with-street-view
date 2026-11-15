import json
import logging
import os
from contextlib import contextmanager
from urllib.parse import urlencode
from uuid import uuid4
import dash_leaflet as dl
from dash import Dash, Input, Output, State, ctx, dcc, html, no_update
from dash.exceptions import PreventUpdate
from hrrr import CACHE, fetch_forecast, get_forecast
from optimizer import optimize

logging.basicConfig(level=logging.INFO)
app = Dash(__name__, title='Radar | Deployment Explorer', update_title='Working…')
server = app.server
server.config['MAX_CONTENT_LENGTH'] = 2*1024*1024

@server.get('/healthz')
def health():
    return {'status':'ok'}

@contextmanager
def work_slot():
    # One expensive request per server to bound screening memory on Render.
    # Shared on disk across Gunicorn workers; no globally shared user polygons.
    slot = next((f'busy:{i}' for i in range(1) if CACHE.add(f'busy:{i}',True,expire=240)),None)
    if slot is None:
        raise ValueError('The server is handling other requests. Please try again in a moment.')
    try:
        yield
    finally:
        CACHE.delete(slot)


def field(label, control, hint=None):
    return html.Div([html.Label(label, htmlFor=control.id), control, html.Small(hint) if hint else None], className='field')


def layout():
    return html.Div([
        dcc.Store(id='forecast-key'), dcc.Store(id='result-data'),
        dcc.Store(id='site-data'), dcc.Download(id='download'),
        html.Header([
            html.Div([html.Span('◉',className='brand-icon'), html.Div([html.H1('Radar Deployment Explorer'),
                html.P('Weather-informed radar deployment')])],className='brand'),
            html.Span('SINGLE RADAR',className='badge')]),
        html.Main([
            html.Aside([
                html.Div([html.Span('01',className='step'),html.H2('Load the forecast')],className='section-title'),
                html.P('Pan and zoom to your study region. Load the latest available HRRR run for that map extent.',className='intro'),
                field('Forecast lead', dcc.Dropdown(id='lead',options=[{'label':f'+{i} hours' if i else 'Analysis (0 hours)','value':i} for i in range(19)], value=3,clearable=False)),
                html.Button('Load HRRR for this map',id='load',className='primary full'),
                dcc.Loading(html.Div('No forecast loaded yet.',id='forecast-status',className='status',role='status'),type='circle'),
                html.Hr(),
                html.Div([html.Span('02',className='step'),html.H2('Draw a deployment area')],className='section-title'),
                html.P('Use the polygon or rectangle tool to select possible deployment areas. You can draw, edit or remove multiple areas.',className='intro'),
                html.Hr(),
                html.Div([html.Span('03',className='step'),html.H2('Find a radar location')],className='section-title'),
                field('Radar range (km)',dcc.Input(id='radius',type='number',min=5,max=150,step=5,value=75)),
                field('Minimum demand reflectivity (dBZ)',dcc.Input(id='threshold',type='number',min=0,max=65,step=5,value=0), 'Positive reflectivity above this threshold contributes to the score.'),
                field('Optimization tolerance',dcc.Dropdown(id='tolerance',options=[{'label':'0.1%','value':.001},{'label':'1%','value':.01},{'label':'5%','value':.05}],value=.01,clearable=False)),
                html.Button('Optimize radar location',id='run',className='primary full'),
                dcc.Loading(html.Div(id='result-status',role='status',className='status'),type='circle'),
                html.Div(id='metrics'),
                html.Hr(),
                html.Div([html.Span('04',className='step'),html.H2('Inspect nearby sites')],className='section-title'),
                field('Search radius (km)',dcc.Input(id='site-radius',type='number',min=.25,max=15,step=.25,value=3),
                      'Search within the drawn area around the BTST location.'),
                field('Maximum distance to a road (m)',dcc.Input(id='road-distance',type='number',min=10,max=500,step=10,value=500)),
                html.Button('Screen nearby sites',id='review',className='primary full',disabled=True),
                dcc.Loading(html.Div(id='site-status',role='status',className='status'),type='circle'),
                html.Div(id='sites'),
                html.Button('Download result · GeoJSON',id='export',className='secondary full',disabled=True),
                html.Details([html.Summary('Data & calculation'),
                    html.P('BTST selects a location within the drawn area to maximize the sum of positive HRRR composite reflectivity inside the radar range. Covered demand is the share of this weight in the loaded forecast; it is not a percentage of land area.'),
                    html.P('The bound gap describes the remaining optimization uncertainty. A time-limited result shows the best location found and its gap.'),
                    html.P('Local site screening uses OpenStreetMap and ESA WorldCover 2021 v200 on a 10 m grid. The 500 m sectors extend from each building or tree feature toward bearings 135–225°; cell edges round exclusions outward. Heights and beam blockage are not modeled.'),
                    html.P('Mapped road proximity does not verify vehicle access or landowner permission. Review shortlisted sites before deployment.'),
                    html.A('OpenStreetMap',href='https://www.openstreetmap.org/copyright',target='_blank'),
                    html.Span(' · '),html.A('ESA WorldCover',href='https://esa-worldcover.org/en/data-access',target='_blank')]),
            ],className='sidebar'),
            html.Section([
                html.Div([html.Span('DEPLOYMENT MAP'),html.Span('Draw → optimize → inspect')],className='map-heading'),
                dl.Map([
                    dl.LayersControl([
                        dl.BaseLayer(dl.TileLayer(
                            url='https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
                            attribution='Imagery © Esri and its imagery contributors'), name='Imagery', checked=True),
                        dl.BaseLayer(dl.TileLayer(
                            url='https://tile.openstreetmap.org/{z}/{x}/{y}.png',
                            attribution='© OpenStreetMap contributors'), name='Streets', checked=False),
                        dl.Overlay(dl.LayerGroup(id='weather'),name='HRRR reflectivity',checked=True),
                    ],position='topright'),
                    dl.FeatureGroup([dl.EditControl(id='draw',position='topleft',
                        draw={'polyline':False,'circle':False,'circlemarker':False,'marker':False,
                              'polygon':{'allowIntersection':False,'shapeOptions':{'color':'#1c514b'}},
                              'rectangle':{'shapeOptions':{'color':'#1c514b'}}},
                        edit={'edit':True,'remove':True})]),
                    dl.LayerGroup(id='solution'),dl.LayerGroup(id='site-layers'),
                    dl.LayerGroup(id='map-location'),dl.ScaleControl(position='bottomleft',imperial=False),
                ],id='map',center=[35.5,-98.3],zoom=7,minZoom=5,maxZoom=18,style={'height':'100%','width':'100%'}),
                html.Div([html.Span('Composite reflectivity'),html.Div(className='colorbar'),
                    html.Div([html.Span('0'),html.Span('20'),html.Span('40'),html.Span('60+ dBZ')],className='legend-ticks')],className='legend'),
                html.Div('NOAA / NCEP HRRR · © OpenStreetMap contributors · ESA WorldCover 2021 (CC BY 4.0)',className='map-footer'),
            ],className='map-panel'),
        ]),
    ])
app.layout = layout


def forecast_label(metadata):
    def stamp(date, time):
        date,time=str(date),str(time).zfill(4)
        return f'{date[:4]}-{date[4:6]}-{date[6:8]} {time[:2]}:{time[2:]} UTC'
    return [html.Strong('HRRR composite reflectivity'),
        html.Div('Initialized '+stamp(metadata['dataDate'],metadata['dataTime'])),
        html.Div('Valid '+stamp(metadata['validityDate'],metadata['validityTime']))]

@app.callback(Output('forecast-key','data'),Output('weather','children'),Output('forecast-status','children'),
              Input('load','n_clicks'),State('map','bounds'),State('lead','value'),prevent_initial_call=True,
              running=[(Output('load','disabled'),True,False)])
def load_forecast(clicks, bounds, lead):
    try:
        bounds = bounds or [[33.4,-103.2],[37.4,-94.2]]
        (south,west),(north,east)=bounds
        with work_slot():
            key, forecast = fetch_forecast([west,south,east,north],lead)
        w,s,e,n=forecast['bounds']
        layer=dl.ImageOverlay(url=forecast['image'],bounds=[[s,w],[n,e]],opacity=.50,interactive=False)
        extent=dl.Rectangle(bounds=[[s,w],[n,e]],color='#60706b',weight=1,dashArray='5 5',fill=False,interactive=False)
        return key,[layer,extent],forecast_label(forecast['metadata'])
    except (ValueError,TypeError) as exc:
        return None,[],html.Span(str(exc),className='error')
    except Exception:
        logging.exception('Forecast download failed')
        return None,[],html.Span('The forecast service is temporarily unavailable. Please try again.',className='error')

@app.callback(Output('solution','children'),Output('metrics','children'),Output('result-status','children'),
              Output('result-data','data'),Output('export','disabled'),
              Input('run','n_clicks'),Input('draw','geojson'),Input('forecast-key','data'),
              Input('radius','value'),Input('threshold','value'),Input('tolerance','value'),
              prevent_initial_call=True,running=[(Output('run','disabled'),True,False)])
def run_optimizer(clicks, geometry, key, radius, threshold, tolerance):
    if ctx.triggered_id != 'run':
        return [],[], '',None,True
    try:
        if any(value is None for value in (radius,threshold,tolerance)):
            raise ValueError('Fill in the radar range, threshold, and tolerance.')
        with work_slot():
            result=optimize(get_forecast(key),geometry,radius,threshold,tolerance)
        result['run_id'] = uuid4().hex
        point=[result['latitude'],result['longitude']]
        layers=[dl.GeoJSON(data={'type':'Feature','geometry':result['coverage'],'properties':{}},
                          options={'style':{'color':'#bd5d32','weight':2,'fillOpacity':.08}}),
                dl.CircleMarker(center=point,radius=8,color='#ffffff',weight=2,fillColor='#bd5d32',fillOpacity=1,
                    children=[dl.Tooltip('Optimized radar location',permanent=True,direction='top'),
                              dl.Popup(f'{point[0]:.5f}, {point[1]:.5f}')])]
        gap=result['relative_gap']
        status='Requested tolerance reached.' if result['termination']=='tolerance' else 'Time or iteration limit reached; best location found is shown.'
        if result['edge_warning']:
            status+=' Coverage reaches beyond the loaded forecast. Load a wider region to include that demand.'
        metrics=html.Div([
            html.Div([html.Small('COVERED DEMAND'),html.Strong(f"{result['covered_demand_percent']:.1f}%")],className='metric'),
            html.Div([html.Small('BOUND GAP'),html.Strong(f'{gap*100:.2f}%' if gap is not None else 'Unbounded')],className='metric'),
            html.Div(f"{point[0]:.5f}, {point[1]:.5f}",className='coordinates'),
            html.Small(f"BTST · Score {result['score']:,.1f} · {result['seconds']:.2f} s · {result['demand_cells']:,} demand cells")
        ],className='metrics')
        return layers,metrics,status,result,False
    except (ValueError,TypeError) as exc:
        return [],[],html.Span(str(exc),className='error'),None,True
    except Exception:
        logging.exception('Optimization failed')
        return [],[],html.Span('Optimization failed. Please check the polygon and try again.',className='error'),None,True

def street_view_url(site):
    params = {'api': 1, 'map_action': 'pano',
              'viewpoint': f"{site['latitude']:.7f},{site['longitude']:.7f}",
              'heading': 315, 'pitch': 0}
    return 'https://www.google.com/maps/@?' + urlencode(params)


def site_links(site):
    coordinates = f"{site['latitude']:.7f},{site['longitude']:.7f}"
    maps_url = 'https://www.google.com/maps/search/?' + urlencode({'api': 1, 'query': coordinates})
    return html.Div([
        html.A('Open in Google Maps', href=maps_url, target='_blank', rel='noopener noreferrer'),
        ' · ',
        html.A('Street View · NW', href=street_view_url(site), target='_blank', rel='noopener noreferrer'),
    ])


@app.callback(Output('map-location', 'children'), Input('map', 'clickData'),
              Input('site-data', 'data'), prevent_initial_call=True)
def inspect_map_location(click, review):
    if ctx.triggered_id != 'map' or not review or not click:
        return []
    coordinates = click.get('latlng')
    if isinstance(coordinates, dict):
        coordinates = (coordinates.get('lat'), coordinates.get('lng'))
    try:
        lat, lon = map(float, coordinates)
    except (TypeError, ValueError):
        return []
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return []
    site = {'latitude': lat, 'longitude': lon}
    popup = dl.Popup(position=[lat, lon], children=html.Div([
        html.Strong('Map location'),
        html.Div(f'{lat:.5f}, {lon:.5f}'),
        site_links(site),
    ]))
    return html.Div(popup, key=uuid4().hex)


@app.callback(Output('review','disabled'), Input('result-data','data'))
def review_available(result):
    return not result


@app.callback(Output('site-layers','children'), Output('sites','children'),
              Output('site-status','children'), Output('site-data','data'),
              Input('review','n_clicks'), Input('result-data','data'),
              Input('site-radius','value'), Input('road-distance','value'),
              prevent_initial_call=True)
def inspect_sites(clicks, result, site_radius, road_distance):
    if ctx.triggered_id != 'review' or not result:
        return [], [], '', None
    try:
        if site_radius is None or road_distance is None:
            raise ValueError('Enter the search radius and maximum road distance.')
        from screening import review_sites
        with work_slot():
            review = review_sites(result, site_radius, road_distance)
        review['run_id'] = result['run_id']
        layers = [
            dl.GeoJSON(data=feature(review['search_polygon'], 'site_search_area'),
                       options={'style': {'color': '#ffda70', 'weight': 2, 'dashArray': '5 5', 'fill': False}},
                       zoomToBounds=True, bubblingMouseEvents=True),
            dl.GeoJSON(data=feature(review['feasible_polygon'], 'screened_deployment_area'),
                       options={'style': {'color': '#7fffb5', 'weight': 1, 'fillOpacity': .25}},
                       bubblingMouseEvents=True),
        ]
        rows = []
        for index, site in enumerate(review['candidates'], 1):
            coords = f"{site['latitude']:.5f}, {site['longitude']:.5f}"
            layers.append(dl.Marker(position=[site['latitude'], site['longitude']], children=[
                dl.Tooltip(f'Site {index}'),
                dl.Popup(html.Div([html.Strong(f'Site {index}'), html.P(coords), site_links(site)]))
            ]))
            rows.append(html.Div([
                html.Strong(f"Site {index} · {site['distance_m']/1000:.2f} km from BTST"),
                html.Div(coords),
                site_links(site)
            ], className='candidate'))
        area = review['screening']['feasible_area_km2']
        rows.append(html.Small('Click anywhere on the map to inspect that location. Street View opens at the nearest available panorama.'))
        return layers, rows, f'{area:.3f} km² passed local screening. Green shading shows the screened areas.', review
    except (ValueError, TypeError) as exc:
        return [], [], html.Span(str(exc), className='error'), None
    except Exception:
        logging.exception('Site screening failed')
        return [], [], html.Span('Site screening could not finish. Try a smaller search radius.', className='error'), None


def feature(geometry, layer, **properties):
    return {'type': 'Feature', 'geometry': geometry, 'properties': dict(properties, layer=layer)}


@app.callback(Output('download','data'), Input('export','n_clicks'),
              State('result-data','data'), State('site-data','data'), prevent_initial_call=True)
def export_result(clicks, result, review=None):
    if not result:
        raise PreventUpdate
    properties = {k:v for k,v in result.items() if k not in ('coverage', 'deployment_polygon')}
    point = {'type': 'Point', 'coordinates': [result['longitude'], result['latitude']]}
    features = [feature(point, 'radar', **properties),
                feature(result['coverage'], 'coverage', radius_km=result['radius_km']),
                feature(result['deployment_polygon'], 'deployment_area')]
    if review and review.get('run_id') == result.get('run_id'):
        features.extend([
            feature(review['search_polygon'], 'site_search_area'),
            feature(review['feasible_polygon'], 'screened_deployment_area', **review['screening'])
        ])
        for index, site in enumerate(review['candidates'], 1):
            point = {'type': 'Point', 'coordinates': [site['longitude'], site['latitude']]}
            features.append(feature(point, 'candidate_site', rank=index, **site, street_view_url=street_view_url(site)))
    collection = {'type': 'FeatureCollection', 'features': features}
    return dcc.send_string(json.dumps(collection, indent=2, allow_nan=False), 'radar-deployment.geojson')


if __name__ == '__main__':
    app.run(host='0.0.0.0',port=int(os.environ.get('PORT',8050)),debug=False)
