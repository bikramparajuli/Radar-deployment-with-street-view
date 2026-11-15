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
