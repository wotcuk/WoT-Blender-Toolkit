"""Research V21: connection-frame angular stiffness and planar contact profile.
The tensor hypothesis is corpus-tested, not a verified Havok runtime algorithm.
Elasticity space axes are RELATIVE TO THE CONNECTION FRAME, not the piece frame.
No source DATA required. Explicit flags/material modulus, no guessed semantics.
"""
import math
import numpy as np
from .havok_connection_codec import frame
from .havok_connection_stiffness import volume_center, stiffness, half_word
from .havok_contact_geometry import planar_contact
from .havok_export_geometry import pack_vector,unpack_vector,pack_positive_vector


def angular_tensor(displacement, area, k, ix, iy):
    """All quantities in connection coordinates; ix/iy centroidal section moments.
    Formula uses diagonal section inertia (principal section axes assumed).
    """
    d=np.asarray(displacement,dtype=float)
    area,k,ix,iy=map(float,(area,k,ix,iy))
    if d.shape!=(3,) or not np.isfinite(d).all() or not np.isfinite([area,k,ix,iy]).all() or min(area,k,ix,iy)<=0:
        raise ValueError('Positive finite area, stiffness, moments and finite displacement required')
    T=k*((d@d)*np.eye(3)-np.outer(d,d)+np.diag([ix,iy,ix+iy])/area)
    if not np.isfinite(T).all() or np.linalg.eigvalsh(T).min()<=0:
        raise ValueError('Invalid angular tensor')
    return T


def principal(T):
    """Choose a proper frame; native eigen ordering/sign convention not assumed.
    Equivalent eigenvalue/frame permutations encode the same tensor.
    """
    T=np.asarray(T,dtype=float)
    if T.shape!=(3,3) or not np.isfinite(T).all() or not np.allclose(T,T.T,rtol=1e-10,atol=1e-12):
        raise ValueError('Symmetric finite tensor required')
    vals,axes=np.linalg.eigh(T);vals=vals[::-1];axes=axes[:,::-1]
    if vals[-1]<=0:raise ValueError('Positive definite tensor required')
    if np.linalg.det(axes)<0:axes[:,-1]*=-1
    restored,step=unpack_vector(pack_positive_vector(vals))
    if restored.min()<=0 or np.max(abs(vals-restored))>step:raise ValueError('Angular elasticity packing precision')
    return restored,frame(axes)


def planar_profile(vertices_a,vertices_b,*,elasticity_a,elasticity_b,flags,user_data=0,distance_tolerance=1e-5):
    """Experimental full profile for opposing planar faces of unrounded solid convex shapes.
    Vertices in common hierarchy coordinates. Returns point, frame, profile for
    V11 compiler explicit contact. Does not infer flags or choose material policy.
    Rotate the contact frame into its principal section axes before diagonalizing
    the angular tensor for each piece. Near-contact uses the stated tolerance; curved faces are outside scope.
    """
    a=np.asarray(vertices_a,dtype=float);b=np.asarray(vertices_b,dtype=float)
    ca=volume_center(a);cb=volume_center(b)
    contact=planar_contact(a,b,distance_tolerance=distance_tolerance)
    if contact is None:raise ValueError('No opposing planar contact')
    o=np.asarray(contact['point']);R=frame(np.column_stack([contact['axis_u'],contact['axis_v'],contact['normal']]))
    ix,iy,ixy=contact['area_moments'];J=np.array([[ix,-ixy],[-ixy,iy]])
    vals,U=np.linalg.eigh(J)
    if np.linalg.det(U)<0:U[:,-1]*=-1
    R[:,:2]=R[:,:2]@U; R=frame(R);ix,iy=map(float,vals);area=contact['area']
    k,depths=stiffness(area,ca,cb,o,R,elasticity_a,elasticity_b)
    words=[0,15360,half_word(area),half_word(k)]
    tensors=[angular_tensor(R.T@(c-o),area,k,ix,iy) for c in (ca,cb)]
    modes=[principal(T) for T in tensors]
    if not isinstance(flags,int) or not 0<=flags<=65535 or not isinstance(user_data,int) or not 0<=user_data<=0xffffffff:
        raise ValueError('Explicit valid flags/user_data required')
    profile=dict(elasticity_frames=[x[1].tolist() for x in modes],angular_elasticities=[x[0].tolist() for x in modes],opaque_data=words,inertia_xx=ix,inertia_yy=iy,flags=flags,user_data=user_data)
    return dict(point=o.tolist(),frame=R.tolist(),profile=profile,area=area,stiffness=k,depths=list(depths),tensors=[x.tolist() for x in tensors])
