"""Bridge generated geometry to V1 reflected fields (not a game asset exporter)."""
import struct
from . import WoT_Havok_Serializer_V1 as s

class Builder:
    def __init__(self, schema):
        self.m={'types':schema['types'],'meta':schema['meta'],'layouts':{},'records':{},'order':[]}
    def type(self,name):
        ids=[t['index'] for t in self.m['types'][1:] if t['name']==name]
        if len(ids)!=1:raise ValueError('Ambiguous or missing type '+name)
        return ids[0]
    def fields(self,tid):
        if tid not in self.m['layouts']:self.m['layouts'][tid]=s.layout(self.m['types'],tid)
        return self.m['layouts'][tid]
    def ref_type(self,tid,path):
        f=next(f for f in self.fields(tid) if f[3]==path)
        if not f[2].endswith('_ref'):raise ValueError('Not a reference')
        return s.hv.effective(self.m['types'][f[4]],'subtype',self.m['types'],0)
    def add(self,tid,rows,flags=32):
        if not rows:return 0
        fields=self.fields(tid);keys={p for _,_,k,p,_ in fields if k!='unreflected'}
        for r in rows:
            if keys!=set(r):raise ValueError('Missing or excess fields for %s: %s'%(self.m['types'][tid]['name'],keys^set(r)))
        cols=[]
        for off,w,k,p,sub in fields:
            if k=='unreflected':cols.append(None)
            elif k=='float_bits':
                if w not in (2,4):raise ValueError('Unsupported float width')
                # WoT hkHalf stores the high 16 bits of float32.
                if w==2 and self.m['types'][sub]['name'] not in ('hkHalf','hkHalf16'):raise ValueError('Unverified 16-bit float type')
                cols.append([int.from_bytes(struct.pack('<f',r[p]),'little') >> (16 if w==2 else 0) for r in rows])
            else:cols.append([int(r[p]) for r in rows])
        idx=len(self.m['records'])+1;self.m['records'][idx]={'type':tid,'count':len(rows),'flags':flags,'columns':cols};self.m['order'].append(idx);return idx
    def array(self,tid,path,rows):return self.add(self.ref_type(tid,path),rows)


def aabb(prefix,box):
    return {prefix+'.'+n+'[%d]'%i: (box[j][i] if i<3 else 0.) for j,n in enumerate(('min','max')) for i in range(4)}


def make_model(schema,mesh,*,radius=0.,user_data=0,shape_tag_codec_info=4294967295, model=None, external_rows=None):
    """Build a native Shape subtree from TYPE-only definitions and fresh geometry.
    No original records. No physics world / resource owner / root container yet.
    """
    b=Builder(schema);
    if model is not None: b.m=model
    shape=b.type('hknpCompressedMeshShape');data=b.ref_type(shape,'$.data');sec=b.ref_type(data,'$.meshTree.sections');prefix='$.meshTree.'
    section_rows=[]
    for v in mesh['sections']:
        rows=[dict(zip(('$.xyz[0]','$.xyz[1]','$.xyz[2]','$.data'),v['nodes'][i:i+4])) for i in range(0,len(v['nodes']),4)]
        row={'$.'+k:v[k] for k in ('firstPackedVertexIndex','firstSharedVertexIndex','firstPrimitiveIndex','firstDataRunIndex','numPackedVertices','numPrimitives','numDataRuns','page','leafIndex','layerData','flags')}
        row['$.nodes']=b.array(sec,'$.nodes',rows);row.update(aabb('$.domain',v['domain']));row.update({'$.codecParms[%d]'%i:x for i,x in enumerate(v['codecParms'])});section_rows.append(row)
    nodes=[dict(zip(('$.xyz[0]','$.xyz[1]','$.xyz[2]','$.hiData','$.loData'),mesh['nodes'][i:i+5])) for i in range(0,len(mesh['nodes']),5)]
    row={prefix+k:mesh[k] for k in ('numPrimitiveKeys','bitsPerKey','maxKeyValue')};row[prefix+'primitiveStoresIsFlatConvex']=mesh.get('primitiveStoresIsFlatConvex',255);row.update(aabb(prefix+'domain',mesh['domain']))
    row[prefix+'nodes']=b.array(data,prefix+'nodes',nodes);row[prefix+'sections']=b.add(sec,section_rows)
    row[prefix+'primitives']=b.array(data,prefix+'primitives',[{'$.indices[%d]'%i:x for i,x in enumerate(v)} for v in mesh['primitives']])
    for k in ('packedVertices','sharedVertices','sharedVerticesIndex'):row[prefix+k]=b.array(data,prefix+k,[{'$':x} for x in mesh[k]])
    row[prefix+'primitiveDataRuns']=b.array(data,prefix+'primitiveDataRuns',[{'$.'+k:x for k,x in v.items()} for v in mesh['primitiveDataRuns']])
    row.update({k:0 for k in ('$.connectivity.headers','$.connectivity.localLinks','$.connectivity.globalLinks')})
    simd_rows=[{**{'$.'+k+'[%d]'%i:x for k in ('lx','hx','ly','hy','lz','hz','data') for i,x in enumerate(v[k])},'$.isLeaf':int(v['isLeaf'])} for v in mesh['simdNodes']]
    row['$.simdTree.nodes']=b.array(data,'$.simdTree.nodes',simd_rows);row['$.simdTree.isCompact']=1;row['$.hasSimdTree']=1
    data_id=b.add(data,[row],16);words=b.array(shape,'$.triangleIsInterior.words',[{'$':x} for x in mesh['triangleIsInterior']]);shape_row={'$.type':9,'$.dispatchType':3,'$.flags':4,'$.numShapeKeyBits':mesh['bitsPerKey'],'$.convexRadius':radius,'$.userData':user_data,'$.properties.properties':0,'$.shapeTagCodecInfo':shape_tag_codec_info,'$.data':data_id,'$.triangleIsInterior.words':words,'$.triangleIsInterior.numBits':mesh['triangleIsInteriorNumBits'],'$.numTriangles':mesh['numTriangles'],'$.numConvexShapes':mesh.get('numConvexShapes',0),'$.externShapes':b.array(shape,'$.externShapes',external_rows or [])}
    shape_id=b.add(shape,[shape_row],16);return b.m,shape_id,data_id


def make_empty_mesh(model, *, radius=0., user_data=0):
    """Native empty triangle mesh. Fresh sentinel fields, not a dummy triangle."""
    b=Builder(model);b.m=model;shape=b.type('hknpCompressedMeshShape');data=b.ref_type(shape,'$.data');prefix='$.meshTree.'
    empty=3.402820018375656e38
    row={prefix+k:0 for k in ('nodes','sections','primitives','sharedVerticesIndex','packedVertices','sharedVertices','primitiveDataRuns','numPrimitiveKeys','bitsPerKey','maxKeyValue','primitiveStoresIsFlatConvex')}
    for name,sign in (('min',1),('max',-1)):
        row.update({prefix+'domain.'+name+'[%d]'%i:sign*empty for i in range(4)})
    simd={**{'$.'+k+'[%d]'%i:(empty if k[0]=='l' else -empty) for k in ('lx','hx','ly','hy','lz','hz') for i in range(4)},**{'$.data[%d]'%i:0 for i in range(4)},'$.isLeaf':0}
    row.update({'$.connectivity.headers':0,'$.connectivity.localLinks':0,'$.connectivity.globalLinks':0,'$.simdTree.nodes':b.array(data,'$.simdTree.nodes',[simd,simd]),'$.simdTree.isCompact':0,'$.hasSimdTree':0})
    data_id=b.add(data,[row],16);words=b.array(shape,'$.triangleIsInterior.words',[{'$':0}]);v={'$.type':9,'$.dispatchType':3,'$.flags':4,'$.numShapeKeyBits':0,'$.convexRadius':radius,'$.userData':user_data,'$.properties.properties':0,'$.shapeTagCodecInfo':4294967295,'$.data':data_id,'$.triangleIsInterior.words':words,'$.triangleIsInterior.numBits':1,'$.numTriangles':0,'$.numConvexShapes':0,'$.externShapes':0}
    return b.add(shape,[v],16)
