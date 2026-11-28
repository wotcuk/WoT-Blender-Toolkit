"""Pro explicit non-contact link. Experimental authored virtual section, not a
native contact-search result. True planar contact keeps the existing recipe.
"""
import math, struct
import numpy as np
from scipy.spatial import ConvexHull
from .havok_io.havok_connection_stiffness import volume_center,bounded_half_word
from .havok_io.havok_connection_angular import angular_tensor,principal
from .havok_io.havok_connection_codec import frame


def virtual_profile(a,b,*,elasticity_a,elasticity_b,flags):
    a,b=np.asarray(a,float),np.asarray(b,float)
    ca,cb=volume_center(a),volume_center(b)
    va,vb=float(ConvexHull(a).volume),float(ConvexHull(b).volume)
    L=min(va,vb)**(1./3.)
    delta=cb-ca;length=float(np.linalg.norm(delta))
    if length>1e-10:n=delta/length
    else:
        q=np.concatenate((a-ca,b-cb));_,_,axes=np.linalg.svd(q,full_matrices=False);n=axes[0]
    ref=np.eye(3)[int(np.argmin(np.abs(n)))];u=np.cross(ref,n);u/=np.linalg.norm(u);v=np.cross(n,u)
    R=frame(np.column_stack((u,v,n)));o=(ca+cb)*.5
    # A small equivalent circular section (1% of smaller volume^(2/3)).
    # This is a weak virtual tie, not a measured common surface.
    area=.01*L*L;I=area*area/(4*math.pi)
    ea,eb=float(elasticity_a),float(elasticity_b)
    if min(ea,eb)<=0 or not np.isfinite([ea,eb]).all():raise ValueError('Positive finite link elasticity required')
    # Coincident/overlapping centers must not produce infinite stiffness.
    depth=max(length*.5,L*.05,1e-9)
    k=area/(2*depth*(1/ea+1/eb))
    words=[bounded_half_word(area),bounded_half_word(k)]
    A,K=[struct.unpack('<e',struct.pack('<H',w))[0] for w in words]
    eig=[principal(angular_tensor(R.T@(c-o),A,K,I,I)) for c in (ca,cb)]
    return dict(point=o.tolist(),frame=R.tolist(),profile=dict(elasticity_frames=[x[1].tolist() for x in eig],angular_elasticities=[x[0].tolist() for x in eig],opaque_data=[0,15360,*words],inertia_xx=I,inertia_yy=I,flags=flags,user_data=0))
