"""Connection quaternion/vector codec and local frame conversion.
The orientation encoding and local-to-hierarchy convention are corpus-tested.
Elasticity principal values/axes remain explicit physical inputs; data[4]
semantics are unknown and must not be synthesized from material guesses.
"""
import struct
import numpy as np
from .havok_export_geometry import pack_axes,decode_axes,pack_vector,unpack_vector
from .havok_fracture_compiler import rotation_matrix,point3


def frame(value):
    a=np.asarray(value,dtype=float)
    if a.shape!=(3,3) or not np.isfinite(a).all() or not np.allclose(a.T@a,np.eye(3),atol=1e-6) or not np.isclose(np.linalg.det(a),1,atol=1e-6):raise ValueError('Proper orthonormal frame required')
    return a


def encode_frame(a):
    a=frame(a);raw=struct.unpack('<4h',pack_axes(a))
    if not np.allclose(decode_axes(raw),a,atol=1e-4):raise ValueError('Quaternion precision')
    return raw


def contact_frame(contact):
    # Proposed authoring convention: x/y tangent, z normal. Not inferred as
    # Havok's exact contact-frame generation policy.
    return frame(np.column_stack([contact['axis_u'],contact['axis_v'],contact['normal']]))


def local_orientation(common_frame,transforms):
    a=frame(common_frame);transforms=list(transforms)
    if len(transforms)!=2:raise ValueError('Two piece transforms required')
    return [encode_frame(rotation_matrix(t['rotation']).T@a) for t in transforms]


def connection_fields(common_frame,transforms,*,elasticity_frames,angular_elasticities,opaque_data,inertia_xx,inertia_yy,flags,user_data=0,local_frames=None):
    """Physical coefficients explicit; compute local joint frame, pack values.
    elasticity_frames supplied in each piece's local frame, NOT common frame.
    """
    orient=local_orientation(common_frame,transforms) if local_frames is None else [encode_frame(a) for a in local_frames]
    if len(orient)!=2:raise ValueError('Two local connection frames required')
    ef=list(elasticity_frames);ae=list(angular_elasticities);d=list(opaque_data)
    if len(ef)!=2 or len(ae)!=2 or len(d)!=4 or any(not isinstance(i,int) or not 0<=i<=65535 for i in d):raise ValueError('Invalid joint profile')
    if not np.isfinite([inertia_xx,inertia_yy]).all() or min(inertia_xx,inertia_yy)<0:raise ValueError('Invalid joint inertia')
    row={'$.inertiaXx':float(inertia_xx),'$.inertiaYy':float(inertia_yy),'$.flags':flags,'$.userData':user_data}
    for j in range(2):
        for k,val in enumerate(orient[j]):row['$.orientation[%d]'%(4*j+k)]=val
        for k,val in enumerate(encode_frame(ef[j])):row['$.elasticitySpace[%d]'%(4*j+k)]=val
        a=point3(ae[j]);raw=pack_vector(a)
        for k,val in enumerate(struct.unpack('<4h',raw)):row['$.angElasticity[%d].values[%d]'%(j,k)]=val
    for j,val in enumerate(d):row['$.data[%d].value'%j]=val
    return row
