"""Validated, fixed display slots for manual game placement and future reservations."""
import re
from display_layout import CAPACITIES,plan_layout
PRESETS={'tv':(1,),'comm':(1,),'widescreen':(1,2,4,6),'secondary':(1,2,4),'laptop':(1,2,4),'gpc':(1,2,3,4,5,6,7,8,9,10,11,12)}
def validate_manual_layout(body,displays):
    if not isinstance(body,dict):raise ValueError('Expected layout object')
    presets=body.get('presets',{})
    # Legacy 3-up secondary grids become 2x2; Ben does not want a 3 grid there.
    if isinstance(presets,dict)and presets.get('secondary')==3:presets={**presets,'secondary':4}
    assignments=body.get('assignments',[])
    style=body.get('layout_style','grid')
    if style not in ('grid','spotlight'):raise ValueError('layout_style must be grid or spotlight')
    if not isinstance(presets,dict)or not isinstance(assignments,list)or len(assignments)>24:raise ValueError('Invalid manual layout')
    for name,count in presets.items():
        if name not in displays or name not in PRESETS or type(count)is not int or count not in PRESETS[name]or count>displays[name].get('max_streams',CAPACITIES[name]):raise ValueError('Unknown display or invalid grid size')
        mode='spotlight'if style=='spotlight'and name=='gpc'else 'grid'
        plan_layout(displays,name,mode,[str(i)for i in range(count)])
    result=[];games=set();slots=set()
    for a in assignments:
        if not isinstance(a,dict):raise ValueError('Invalid game placement')
        gid,name,slot=a.get('game_id'),a.get('display'),a.get('slot')
        if not isinstance(gid,str)or not re.fullmatch(r'[A-Za-z0-9_-]{1,180}',gid):raise ValueError('Invalid game ID')
        if name not in presets or type(slot)is not int or not 0<=slot<presets[name]:raise ValueError('Invalid display slot')
        if gid in games or(name,slot)in slots:raise ValueError('Duplicate game or occupied slot')
        games.add(gid);slots.add((name,slot));result.append(dict(game_id=gid,display=name,slot=slot))
    out=dict(presets=presets,assignments=result)
    if style!='grid':out['layout_style']=style
    return out

def manual_placements(layout,displays,active_ids):
    style=layout.get('layout_style','grid')
    grids={name:plan_layout(displays,name,'spotlight'if style=='spotlight'and name=='gpc'else 'grid',[str(i)for i in range(count)])for name,count in layout['presets'].items()}
    return [{**grids[a['display']][a['slot']],'stream_id':a['game_id']}for a in layout['assignments']if a['game_id']in active_ids]
