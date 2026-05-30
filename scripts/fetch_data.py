import requests
import json
import math
import os
import networkx as nx

def haversine(lat1, lon1, lat2, lon2):
    """Calculate the Haversine distance in meters between two points."""
    R = 6371000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    a = math.sin(delta_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c

def fetch_cologne_transit_data():
    overpass_url = "http://overpass-api.de/api/interpreter"
    
    # 1. Expanded Overpass Query for Rail Infrastructure
    overpass_query = """
    [out:json][timeout:600];
    (
      relation["route"="tram"](around:20000, 50.9432, 6.9583);
      relation["route"="light_rail"](around:20000, 50.9432, 6.9583);
      relation["route"="subway"](around:20000, 50.9432, 6.9583);
      relation["route"="train"](around:20000, 50.9432, 6.9583);
      relation["route"="railway"](around:20000, 50.9432, 6.9583);
      relation["route"="s-bahn"](around:20000, 50.9432, 6.9583);
      relation["public_transport"="stop_area"](around:20000, 50.9432, 6.9583);
      way["railway"="tram"](around:20000, 50.9432, 6.9583);
      way["railway"="light_rail"](around:20000, 50.9432, 6.9583);
      way["railway"="rail"](around:20000, 50.9432, 6.9583);
      way["railway"="subway"](around:20000, 50.9432, 6.9583);
      node["railway"~"station|halt"](around:20000, 50.9432, 6.9583);
      node["public_transport"="station"](around:20000, 50.9432, 6.9583);
    );
    (._;>;);
    out body;
    """
    
    print("Sending expanded query to Overpass API (this may take a couple of minutes)...")
    headers = {"User-Agent": "CologneTransitAI/3.0 (Python script)"}
    response = requests.post(overpass_url, data=overpass_query, headers=headers, timeout=400)
    response.raise_for_status()
    
    print("Parsing JSON response...")
    data = response.json()
    elements = data.get('elements', [])
    
    nodes = {}
    ways = {}
    route_relations = []
    stop_area_names = {}
    
    for el in elements:
        if el['type'] == 'node':
            nodes[el['id']] = el
        elif el['type'] == 'way':
            ways[el['id']] = el
        elif el['type'] == 'relation':
            tags = el.get('tags', {})
            if tags.get('type') == 'route':
                route_relations.append(el)
            elif tags.get('public_transport') == 'stop_area':
                name = tags.get('name') or tags.get('official_name')
                if name:
                    for member in el.get('members', []):
                        if member['type'] == 'node':
                            stop_area_names[member['ref']] = name
                            
    print(f"Loaded {len(nodes)} nodes, {len(ways)} ways, {len(route_relations)} routes, {len(stop_area_names)} mapped stop_areas.")
    
    # 2. Extract all potential stops and resolve initial names
    all_route_stops = set()
    for rel in route_relations:
        for member in rel.get('members', []):
            if member['type'] == 'node' and member['ref'] in nodes:
                role = member.get('role', '')
                if role in ('stop', 'stop_entry_only', 'stop_exit_only', 'station', 'platform', 'stop_position', ''):
                    all_route_stops.add(member['ref'])
                    
    # Include standalone stations/halts
    for nid, node in nodes.items():
        tags = node.get('tags', {})
        if tags.get('railway') in ('station', 'halt') or tags.get('public_transport') == 'station':
            all_route_stops.add(nid)
                    
    output_nodes = {}
    for s in all_route_stops:
        stop_node = nodes[s]
        
        # A. Check stop_area mapping
        name = stop_area_names.get(s)
        
        # B. Check direct tags hierarchy
        if not name:
            s_tags = stop_node.get('tags', {})
            name = (
                s_tags.get('name') or 
                s_tags.get('official_name') or 
                s_tags.get('alt_name') or 
                s_tags.get('ref_name') or 
                s_tags.get('description')
            )
            
        output_nodes[s] = {
            'id': s,
            'lat': stop_node['lat'],
            'lon': stop_node['lon'],
            'name': name
        }
        
    # 3. Nearest Neighbor Name Fallback
    named_nodes = [n for n in output_nodes.values() if n['name']]
    unnamed_nodes = [n for n in output_nodes.values() if not n['name']]
    
    for unode in unnamed_nodes:
        best_name = None
        min_dist = float('inf')
        for nnode in named_nodes:
            if abs(unode['lat'] - nnode['lat']) > 0.0015 or abs(unode['lon'] - nnode['lon']) > 0.0025:
                continue
            dist = haversine(unode['lat'], unode['lon'], nnode['lat'], nnode['lon'])
            if dist < min_dist and dist <= 100:
                min_dist = dist
                best_name = nnode['name']
                
        if best_name:
            unode['name'] = best_name
            
    # 4. Build edges from Route Relations
    output_edges = []
    
    def add_edges_for_stops(line_ref, stops, track_graph, route_mode=None):
        mapped_stops = []
        for s in stops:
            if s not in output_nodes:
                continue
            # Drop strictly unnamed nodes, which bridges the edge
            if not output_nodes[s]['name']:
                continue
            if s in track_graph:
                mapped_stops.append((s, s))
            else:
                slat, slon = nodes[s]['lat'], nodes[s]['lon']
                best_node, min_dist = None, float('inf')
                for tn in track_graph.nodes():
                    dist = haversine(slat, slon, nodes[tn]['lat'], nodes[tn]['lon'])
                    if dist < min_dist:
                        min_dist, best_node = dist, tn
                if best_node and min_dist < 300:
                    mapped_stops.append((s, best_node))
                    
        for i in range(len(mapped_stops) - 1):
            s1, t1 = mapped_stops[i]
            s2, t2 = mapped_stops[i+1]
            if t1 == t2: continue
            
            try:
                path = nx.shortest_path(track_graph, t1, t2, weight='weight')
                geom, total_dist = [], 0
                if s1 != t1:
                    geom.append([nodes[s1]['lat'], nodes[s1]['lon']])
                    total_dist += haversine(nodes[s1]['lat'], nodes[s1]['lon'], nodes[t1]['lat'], nodes[t1]['lon'])
                for j in range(len(path) - 1):
                    u, v = path[j], path[j+1]
                    edge_data = track_graph[u][v]
                    if not geom: geom.append([nodes[u]['lat'], nodes[u]['lon']])
                    geom.append([nodes[v]['lat'], nodes[v]['lon']])
                    total_dist += edge_data['weight']
                if s2 != t2:
                    geom.append([nodes[s2]['lat'], nodes[s2]['lon']])
                    total_dist += haversine(nodes[t2]['lat'], nodes[t2]['lon'], nodes[s2]['lat'], nodes[s2]['lon'])
                    
                output_edges.append({
                    'source': s1, 'target': s2, 'line': line_ref,
                    'length': total_dist, 'geometry': geom, 'osm_route': route_mode
                })
            except nx.NetworkXNoPath:
                lat1, lon1, lat2, lon2 = nodes[s1]['lat'], nodes[s1]['lon'], nodes[s2]['lat'], nodes[s2]['lon']
                dist = haversine(lat1, lon1, lat2, lon2)
                output_edges.append({
                    'source': s1, 'target': s2, 'line': line_ref,
                    'length': dist, 'geometry': [[lat1, lon1], [lat2, lon2]], 'osm_route': route_mode
                })
                
    for rel in route_relations:
        tags = rel.get('tags', {})
        line_ref = tags.get('ref') or tags.get('name') or str(rel['id'])
        route_mode = tags.get('route')
        
        stops, way_members = [], []
        for member in rel.get('members', []):
            if member['type'] == 'way' and member['ref'] in ways:
                way_members.append(member['ref'])
            elif member['type'] == 'node' and member['ref'] in nodes:
                stops.append(member['ref'])
                
        if len(stops) < 2: continue
        
        track_graph = nx.Graph()
        for wid in way_members:
            way = ways[wid]
            wnodes = way.get('nodes', [])
            for i in range(len(wnodes) - 1):
                u, v = wnodes[i], wnodes[i+1]
                if u in nodes and v in nodes:
                    dist = haversine(nodes[u]['lat'], nodes[u]['lon'], nodes[v]['lat'], nodes[v]['lon'])
                    track_graph.add_edge(u, v, weight=dist)
                    
        add_edges_for_stops(line_ref, stops, track_graph, route_mode)
        
    # 5. Build edges from standalone named Infrastructure Ways (Rail)
    for wid, way in ways.items():
        w_tags = way.get('tags', {})
        if w_tags.get('railway') in ('rail', 'light_rail', 'tram', 'subway'):
            rw_type = w_tags.get('railway')
            line_ref = w_tags.get('name') or w_tags.get('ref')
            if not line_ref:
                if rw_type in ('tram', 'light_rail'):
                    line_ref = "Tram/LightRail"
                else:
                    line_ref = "Regional/S-Bahn"
            
            wnodes = way.get('nodes', [])
            stops = [n for n in wnodes if n in output_nodes]
            if len(stops) < 2: continue
            
            track_graph = nx.Graph()
            for i in range(len(wnodes) - 1):
                u, v = wnodes[i], wnodes[i+1]
                if u in nodes and v in nodes:
                    dist = haversine(nodes[u]['lat'], nodes[u]['lon'], nodes[v]['lat'], nodes[v]['lon'])
                    track_graph.add_edge(u, v, weight=dist)
                    
            add_edges_for_stops(line_ref, stops, track_graph, rw_type)

    # Clean up: only keep nodes that are connected in the graph AND have a name
    connected_nodes = set()
    for e in output_edges:
        connected_nodes.add(e['source'])
        connected_nodes.add(e['target'])
        
    final_nodes = [n for n in output_nodes.values() if n['id'] in connected_nodes and n['name']]
    
    print(f"Processed into {len(final_nodes)} named stations and {len(output_edges)} bridged edges.")
    
    out_dir = os.path.join(os.path.dirname(__file__), '..', 'data')
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.normpath(os.path.join(out_dir, 'cologne_network.json'))
    
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump({'nodes': final_nodes, 'edges': output_edges}, f, ensure_ascii=False, indent=2)
    print(f"Successfully saved full network to {out_path}")
    
    # Calculate rail lines
    rail_count = sum(1 for e in output_edges if e.get('osm_route') in ('tram', 'light_rail') or "Tram" in str(e.get('line')) or "LightRail" in str(e.get('line')))
    print(f"Total Rail lines saved: {rail_count}")

if __name__ == "__main__":
    fetch_cologne_transit_data()
