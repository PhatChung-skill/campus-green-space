import sys, os
sys.path.insert(0, r'd:\CampusMap_Project')
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
import django
django.setup()
from map_app.models import Room
from map_app.environment import predict_room_environment

rooms = Room.objects.filter(floor__building__campus_id=1, room_type__in=['classroom', 'lab']).select_related('floor__building')
print(f'Total study rooms in LVS: {rooms.count()}')

preds = []
for r in rooms:
    p = predict_room_environment(r, target_hour=10.0)
    preds.append((r, p))

preds.sort(key=lambda x: (x[1]['temperature'], -x[1]['evaluation']['score']))
print('Top 5 coolest study rooms at 10:00:')
for r, p in preds[:10]:
    ev = p['evaluation']
    print(f"  {r.name} ({r.floor.building.name} - {r.floor.name}): temp={p['temperature']}C, score={ev['score']}, badge={ev['badge']}")

print('\nTop 5 hottest study rooms at 10:00:')
for r, p in preds[-5:]:
    ev = p['evaluation']
    print(f"  {r.name} ({r.floor.building.name} - {r.floor.name}): temp={p['temperature']}C, score={ev['score']}, badge={ev['badge']}")

# Count how many have good/normal comfort
good_rooms = [x for x in preds if x[1]['evaluation']['status_level'] == 'good']
normal_rooms = [x for x in preds if x[1]['evaluation']['status_level'] == 'normal']
warning_rooms = [x for x in preds if x[1]['evaluation']['status_level'] == 'warning']
print(f'\nBreakdown: good={len(good_rooms)}, normal={len(normal_rooms)}, warning={len(warning_rooms)}')
