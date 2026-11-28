"""Optional headless Blender input adapter. Not registered, no panels/operators.
Call from Blender Python with an explicit object list and common shape frame.
No original Havok file. No implicit use of Blender material index as shape tag.
"""
from .havok_io.havok_geometry_compiler import compile_mesh
from .havok_io.havok_blender_bridge import havok_xyz


def extract_objects(objects, shape_frame, depsgraph, *, tag_for_polygon, interior_for_triangle, max_vertex_error=0.001):
    """shape_frame: world matrix defining the shape's local coordinate system.
    tag_for_polygon(original_object, evaluated_polygon) -> uint16 native shape tag.
    interior_for_triangle(original_object, evaluated_polygon, loop_triangle) -> 0/1.
    Explicit callbacks prevent guessing the user's material or fracture settings.
    Modifiers are evaluated, n-gons triangulated, mirrored transforms correct winding.
    """
    vertices=[];faces=[];tags=[];interior=[]
    inv=shape_frame.inverted()
    for obj in objects:
        if obj.type!='MESH':raise ValueError('Not a mesh: '+obj.name)
        evaluated=obj.evaluated_get(depsgraph);mesh=evaluated.to_mesh()
        if mesh is None:raise ValueError('Cannot evaluate mesh: '+obj.name)
        try:
            transform=inv @ evaluated.matrix_world;flip=transform.to_3x3().determinant()>0
            if transform.to_3x3().determinant()==0:raise ValueError('Singular mesh transform: '+obj.name)
            start=len(vertices);vertices.extend(havok_xyz(transform @ v.co) for v in mesh.vertices)
            mesh.calc_loop_triangles()
            for tri in mesh.loop_triangles:
                polygon=mesh.polygons[tri.polygon_index];indices=tuple(start+i for i in tri.vertices)
                if flip:indices=(indices[0],indices[2],indices[1])
                faces.append(indices);tags.append(tag_for_polygon(obj,polygon));interior.append([interior_for_triangle(obj,polygon,tri)])
        finally:evaluated.to_mesh_clear()
    return dict(kind='CompressedMesh',vertices=[list(v) for v in vertices],faces=[list(f) for f in faces],tags=tags,interior=interior,max_vertex_error=max_vertex_error)


def compile_objects(objects, shape_frame, depsgraph, *, tag_for_polygon, interior_for_triangle, max_vertex_error=0.001):
    """Legacy standalone mesh compiler wrapper; same API as V1."""
    spec=extract_objects(objects,shape_frame,depsgraph,tag_for_polygon=tag_for_polygon,interior_for_triangle=interior_for_triangle,max_vertex_error=max_vertex_error)
    return compile_mesh(spec['vertices'],spec['faces'],tags=spec['tags'],interior=spec['interior'],max_vertex_error=spec['max_vertex_error'])
