"""Placement of compressed meshes by typed body/compound references.
A mesh with several distinct placements is kept in its own coordinates, never guessed.
"""
from collections import defaultdict
from .havok_editor_graph import ref
from mathutils import Matrix, Quaternion, Vector

BASIS=Matrix(((1,0,0,0),(0,0,-1,0),(0,1,0,0),(0,0,0,1)))

def transform(pos,rot,scale=(1,1,1)):
    q=Quaternion((rot[3],rot[0],rot[1],rot[2]))
    if q.magnitude<1e-8:raise ValueError('Invalid quaternion')
    q.normalize()
    return BASIS @ Matrix.LocRotScale(Vector(pos[:3]),q,Vector(scale)) @ BASIS.inverted()

def instance_transform(inst):
    p=inst['translation'];s=inst['scale']
    return transform([p[k] for k in 'xyz'],inst['rotation'],[s[k] for k in 'xyz'])

def placements(rd, graph):
    choices=defaultdict(list)
    def walk(shape,mat,body,seen):
        if not shape or shape in seen or len(seen)>48:return
        it=rd.item(shape)
        for s in rd.read(shape):
            if it['type']=='hknpCompressedMeshShape':
                d=ref(s,'data')
                if d:choices[d].append((mat.copy(),body))
            elif it['type']=='hknpCompoundShape':
                for inst in rd.read(ref(s.get('instances',{}),'elements')):
                    child=ref(inst,'shape')
                    if child:
                        try:m=instance_transform(inst)
                        except (ValueError,KeyError,TypeError):continue
                        walk(child,mat@m,body,seen|{shape})
    for b in graph['bodies']:
        if b['shape']:
            walk(b['shape'],transform(b['position'],b['orientation']),(b['item'],b['element']),set())
    out={}; ambiguous=[]; owners={}
    for d,rows in choices.items():
        m=rows[0][0]
        if all(max(abs(x-y) for a,b in zip(m,n) for x,y in zip(a,b))<1e-6 for n,_ in rows) and abs(m.determinant())>1e-8:
            out[d]=m
        else:ambiguous.append(d)
        for _,body in rows:owners.setdefault(body,set()).add(d)
    return out,ambiguous,owners
