"""Replace one CAkSound's media, never its HIRC identity or graph."""
import copy
import os
import uuid

MEDIA_FIELDS = ('name','source_audio_path','audio_path','audio_backend','audio_source_ext','audio_edit','kind','media_replacement_token')


def sound_id(v):
    return int(v.get('sound_id') or v.get('source_sound_id') or 0) & 0xffffffff


def replace_record_audio(record, sid, prepared):
    """Stage replacement; no graph edits, no writes to Blender data."""
    sid=int(sid)&0xffffffff
    if not sid or not any(int(o.get('type_id',0))==2 and int(o.get('object_id',0))==sid for o in record.get('hirc_graph',{}).get('objects',[])):
        raise ValueError('Select an existing Sound before replacing audio')
    variants=record.get('variants') or []
    if not any(sound_id(v)==sid for v in variants):
        raise ValueError('Sound has no editable audio row')
    values={'name':os.path.basename(prepared['source_path']),
            'source_audio_path':prepared['source_path'],'audio_path':prepared['managed_path'],
            'audio_backend':prepared['backend'],'audio_source_ext':prepared['source_ext'],
            'kind':'DIRECT_AUDIO','audio_edit':{},'media_replacement_token':uuid.uuid4().hex}
    for v in variants:
        if sound_id(v)==sid:
            v.update(copy.deepcopy(values))
    record['mode']='EDITABLE_VARIANTS' if record.get('source') else 'DIRECT_AUDIO'
    return record


def propagate_replacements(project, event_name, changed):
    """Shared CAkSound is one object across event projections. Do not match WEM IDs.
    Preserve other projections' own variant identity, role and weight.
    """
    by_id={sound_id(v):v for v in changed if sound_id(v) and v.get('media_replacement_token')}
    if not by_id:return
    source_bank=int(project.get('events',{}).get(event_name,{}).get('source_bank_id') or 0)
    for name, rec in project.get('events',{}).items():
        if name==event_name:continue
        other_bank=int(rec.get('source_bank_id') or 0)
        if source_bank and other_bank and source_bank!=other_bank:continue
        for v in rec.get('variants') or []:
            new=by_id.get(sound_id(v))
            if new:
                for k in MEDIA_FIELDS:
                    if k in new:v[k]=copy.deepcopy(new[k])
                rec['mode']='EDITABLE_VARIANTS' if rec.get('source') else 'DIRECT_AUDIO'
