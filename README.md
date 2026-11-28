# WoT-Blender-Toolkit
Advanced skeletal modding suite for World of Tanks &amp; BigWorld Engine. Full bone hierarchy support with direct skin-weight painting in Blender 4.3. Engineered for high-precision tank modeling and custom .primitives workflows. A panel for directly importing from the game has also been added.This project is an improved version, with added features, of the Blender Tank Viewer Add-on developed by **SkepticalFox.** I used many sources while developing this addon, I can't mention them all here, but I want to mention that I took the **GeoSpritesV2** node structure, which was made for VFX effects, and modified it for WoT.
## **Features currently supported by the addon imports:**
- You can import the model using the .model, .primitives_processed, and .visual_processed files.
- Imported models have a bone painting(vertex weight painting); you can see it in the Weight painting section.
- If the imported model has vertex coloring, the alpha channel is connected by default.
- If you try to import textures during the import process, the code automatically attempts to find the textures using a hierarchy scan, so the textures of the materials are included in the import.
- By pressing the N key, you can open a menu that directly scans the game's .pkg files and imports the desired vehicle model along with its textures.
- Direct import .seq files.
- Direct import .prefab files.
- Direct import .havok files.
- Direct import .bnk (for audio mods) files.
## **Features currently supported by the addon:**
- All models can be exported with a 40-byte vertex format with bone components. The exported bones are exported/imported with their inclined axes.
- For exported models, .model, .visual, .primitives, and texture files are automatically created. Depending on the export location, the res_mods hierarchy attempts to write to the .visual and .model files. If the path is incorrect, the game will crash when trying to load the model.
- Texture changes you make in Blender are saved as modified .dds files in the export folder during export. If there is a hierarchy for tanks (tank_name/normal/lod0), texture files are saved directly to the (tank_name) folder; if the file path cannot be found, they are saved to the model's folder.
- Although simple lighting models can currently be imported, they cause problems during export. The main reason for this is that the .visual file is written differently. If you replace the mesh names in the original .visual file with those in the exported file and use that file, you can export the lighting models (with vertex colors).
- The quick export shortcut can be changed in the addon settings.
- Direct import and export .seq files. (for VFX DEV)
- Direct import and export .prefab files. (DEV)
- Direct import and export .havok files.
- Direct import and export .bnk (for audio mods) files.
- Direct import and export .anim_processed files.
## **Features I plan to add in the future:** 
- Writing automated scripts 
- An easy event triggered script writer. Its purpose is to specify when and at what times in-game files like havok, anim_processed, seq, and prefab will be triggered, using pre-prepared schematics in Blender (e.g., "play test.seq after tank fire, stop after 20 seconds," "play test.seq -> vfx, sound, animation, lighting effects").
## Stability status:
If you find any bugs in ✅ cases, please be sure to report them. There is no need to report bugs in ❌ cases; they are still under development, and by the time you report them, the version I have will likely have already changed. It is possible that I have already noticed and fixed the bugs in ⚠️ cases, but it is still worth reporting them.

✅ The 40-byte model (skinned and normal) (import-export-editor)  has been thoroughly tested and works quite stably.
✅ The WoT file system has been thoroughly tested and is working quite stably. (Not tested at different resolutions) (You need to extract BNK files to resmods before importing them from packs)
✅ Wot seq editor (import-export-editor) has been thoroughly tested and works quite stably.
✅ Vertex color (import-export-editor) and material properties have been thoroughly tested and works quite stably.
✅  Anim_processed (import-export-editor) has been thoroughly tested and works quite stably.
✅ Havok (export-editor) has been thoroughly tested and works quite stably.
⚠️ Since not all shaders are supported, the texture connections for a very small number of models are not fully established.
⚠️ Except for the 40-byte format, the other vertex formats have not been sufficiently tested.
⚠️ Wwise and the .bnk editor (including those within sequences and prefabs) have not been sufficiently tested; a simple tree structure works in-game, but 3D audio has not yet been tested.
❌ VFX and EFF (import-export-editor) are not yet fully working.
❌ The physical track system in the chassis editor has not been resolved and remains unusable for now.
❌ Prefab files are extremely complex for blender editor and still lack many bugs and implementations.
❌ Although the `seq` and `anim_processed` systems are present in the add-on, I haven't had the time to explain them in readme yet.
❌ Havok import side will be corrected.

*Please feel free to ask if there is any feature you would like to see added or if you have any questions.*
/---------------------------------------------------------------------------------------------
## **Version 3.0.0 changes:**
- New Wot File System on blender File View added.
- New Wwise sound editor added.
- Support added for .prefab, .seq, and .bnk files for audio and animation (available for use, but may contain many bugs; please report any bugs encountered during development). Details are explained below.
- Tank names are now read from the game's language from packs.
- A new VFX engine mechanism has been added; it is not currently functional and will likely be removed in the future. I recommend designing effects using the unified editor. I have to maintain some representation of these effects in Blender as well, because animations and certain other files rely on them.
- Support for exporting `.anim_processed` files has been added, and they can now be invoked via `.seq` files; to load an animation into the game, you simply need to call the `.seq` file using a script.
- Features for creating wot models and wot materials from scratch have been added.
- Added the ability to manually specify an export format for textures.
- Havok import-export features have been added (not very user-friendly, but at least you can edit the models).
- A segmented chassis system has been added. Three chassis visualization stages have been implemented (physical, .visual, and .track). The physical chassis is not yet complete and does not function entirely as intended.
- A more organized code and folder structure was implemented.
- A feature has been added to edit files from the Wot file system by unpacking and repacking them via Blender. Please note that not all file types are currently supported, and there may be some bugs—your feedback is appreciated. (Supported formats: .xml, .seq, .prefab, .pyc, .vfx, .vfxbin, .eff, .effbin)
- Minor bug fixes and overall stability improvements
- Other features that I haven't mentioned may have been added.
/---------------------------------------------------------------------------------------------
## **How to install:** 
(The images are from version 2.0, but the installation steps remain the same)
Download the project files directly as a zip file 

![Pasted image 20260402100858](images%20(readme)/Pasted%20image%2020260402100858.png)

and extract them into the Blender folder (Blender Foundation\Blender 4.3\4.3\scripts\addons_core), meaning the files should be in the (Blender Foundation\Blender 4.3\4.3\scripts\addons_core\WoT-Blender-Toolkit-main) folder. The main installation location of Blender is usually (C:\Program Files\Blender Foundation). After setup, activate the addon from the addon settings and assign your own quick export key.

![Pasted image 20261117183527](images%20(readme)/Pasted%20image%2020261117183527.png)

You can then set your game location and the quick export shortcut from here:

![Pasted image 20261117183604](images%20(readme)/Pasted%20image%2020261117183604.png)

If you have Unified Editor, you can use its packager to compile .vfx files (I don't recommend this option because packaging takes too long, so I wrote my own packager code, but it can be tried if my code fails). If you also select the Target .vfxbin file, you need to select the file of the .vfx effect you want to modify live in the game's memory. (Please do not attempt to develop VFX using my add-on for the time being; you may import and use existing in-game VFX effects for sequence purposes.)

![Pasted image 20260628194346](images%20(readme)/Pasted%20image%2020260628194346.png)

/---------------------------------------------------------------------------------------------
# **How to use:**
## 1. Automatic import:

After turning on the blender, press the N button to open and close the side menus.

![Pasted image 20260402101516](images%20(readme)/Pasted%20image%2020260402101516.png)

![Pasted image 20260402102251](images%20(readme)/Pasted%20image%2020260402102251.png)

 ⓘ *The gun part changes live depending on its compatibility with the turret part (the location where the model is called within the .xml file is inside the turret), and since tanks usually have only one hull model (you can't create a hull by searching, except for the Steel Hunter), the information in the skin section is now obtained directly from the .xml file instead of searching through packages. The information in the Available loads section is updated according to the folder where the .model files are located.*![1](Gifs/1.gif)

After finding your tank, the models are loaded according to the option you choose from the extra settings: Normal model (the one that is not destroyed and is visible in the game), Havok (to be mentioned later) and Crashed (the destroyed tank model). If you are going to work on a large number of models, I recommend that you do not use the segmented chassis option. If the model you choose has a skin (some skins have the hull in different locations, so only the turret and chassis may be included), you need to select a skin from the skin list. Based on all the above selections, all available LODs within that package file are presented as options. Since LOD0 is the most detailed model, if you are doing a simple operation, I recommend loading and modifying the LOD0 model and exporting it using quick export. And press the LOAD button.Blender may freeze for a while, but this is normal because import and export processes take time. Instead of showing it at the bottom, I moved it to the top of the cursor. After loading your model, you can switch to material mode to see the texture on the tank. Hold down the Z key and select the option at the bottom.

![Pasted image 20260628204346](images%20(readme)/Pasted%20image%2020260628204346.png)

![Pasted image 20260628204417](images%20(readme)/Pasted%20image%2020260628204417.png)

/---------------------------------------------------------------------------------------
## 2. Manual import:
If you are importing a model from a folder instead of a tank directly from the game, simply click File > Import > BigWorld(.model) and select the .model or .visual_processed file. However, for model import, the .primitives_processed file and the .visual or .visual_processed file must be present. Don't worry if the model is at the Earth's origin when you perform a manual import, because whether you load the entire tank model or just a single model, the export code always considers the SceneRoot nodes on the models as the origin. In other words, all the tank's parts are actually located at the Earth's origin; the game combines these parts by moving them from their SceneRoot locations to the positions of nodes like V and Hp_gunJoint.

![Pasted image 20261117192103](images%20(readme)/Pasted%20image%2020261117192103.png)

If you want to quickly export models you've manually imported, like a tank, you need to create a root node named "tank" (the name in the package) and make it the parent of all turret, hull, and chassis root nodes. You can do this by selecting the other root nodes, then selecting the node you just created and pressing CTRL+P while your mouse is inside the scene. You need to add a Custom Property to the main parent node (Tank name) and create a configuration there with the Property name **bw_export_base_path** of **type String**. Inside this property, you need to write the file path to which the exported files will be sent (e.g., vehicles/russian/R45_IS-7/skins/NYst/normal/) *without creating the lod folder.* Finally, you need to add two settings named **bw_export_filename** and **wot_part** (**type String**) to the Custom properties section of the Sceneroot file for the models you imported. In the wot_part section, specify the part **(Chassis, Hull, Turret, Gun)**, and in the bw_export_filename section, specify the export name. It is very important that the bw_export_filename name matches the original file name because this name is also written in the .model file, and the game understands the function of the models based on their file names.

![Pasted image 20260628205114](images%20(readme)/Pasted%20image%2020260628205114.png)

That's all for the model import process.
/---------------------------------------------------------------------------------------
## 3. Wot File System (Added in 3.0):

This is a file explorer designed for navigating directly through the game's packages. During import, you can load files directly from the game's packages into the World of Tanks file system without needing to extract them first. Similarly, during export, you can select a file location within the packages, and the tool will automatically recreate that same directory structure inside the `res_mods` folder. Furthermore, by accessing the World of Tanks file system—without needing to perform a formal import or export—you can open files from the game packages or the `res_mods` folder, edit them as text directly within Blender, and save your changes back (text editing DEV have some bugs) It has been created for convenience and does not, in any way, corrupt or damage the game's original package files; any actions such as cutting or deleting will only affect files located within the `res_mods` folder. It has 4 different usage modes:
- File selection
- Folder selection
- File or folder selection (if you select a file, that file will be imported; if you select a folder, that path will be saved for export)
- File explorer without file selection (opened files are edited in a text editor) !DEV
Assignable shortcut key

![Pasted image 20261124202331](images%20(readme)/Pasted%20image%2020261124202331.png)

To use the File Explorer without file selection, you can use the "Wot File Explorer" button located at the bottom of the window.

![Pasted image 20261124202418](images%20(readme)/Pasted%20image%2020261124202418.png)

 Copied and cut files are placed directly onto the Windows clipboard (for instance, you can paste a file you have copied using the file system in Blender onto your desktop). You can select files with a left-click and open the properties menu with a right-click (such as copy, paste, export to resmods). The files you add will not change the game packages; they affect the 'res_mods' folder, and they also do not change wotmod files. Upon first use or after new game updates, the game's packages may need to be parsed or reparsed this is done automatically but may take some time. In cases such as missing files, check the refresh button.
 
 
![Pasted image 20261124204030](images%20(readme)/Pasted%20image%2020261124204030.png)

![Pasted image 20261125103926](images%20(readme)/Pasted%20image%2020261125103926.png)

## 4. Wot Havok (Added in 3.0): 
 This system took up a significant amount of my time; I sought help from AI and went through nearly 100 iterations. I will explain this in a clear and detailed manner, as there are very few tools available for developing Havok files specifically for WoT. To understand this system, it is important to first grasp the fundamental definitions I have provided. I should mention that the generated Havok objects disappear after a certain time according to a global parameter in the game's config file. You can increase this value if you want, but this might cause a drop in FPS in scenes with a lot of destruction, and I could enable this API for a single object in Python using a DLL that doesn't have an API open, but this might be an illegal mod. Therefore, right now, we have no choice but to ask the developers to give us this option for optimization (I've searched many ways, including prefabs, but I haven't found a way to control this time (for a single object)).

### 4.1. Definitions and Conditions:
What is Havok, and what does it do? Havok is a system that plays a major role in the physics engine of World of Tanks. Examples of its application include tank armor models, as well as collisions involving the ground, buildings, and various objects. To be able to do these things (creating a Havok file from scratch or modifying an existing one), it is necessary to understand the contents of Havok files. If you're only going to use easy mode(It's still useful for you to know this.), you don't really need to know these things, but you can't use many of the features in Havok in easy mode.

ⓘ*Some of the terms I’ve used here might not be entirely accurate, but I built the add-on based on these definitions show some understanding.*
#### 4.1.1. Module:
Modules are the first thing checked when a Havok file is executed, so I felt this was the first topic I should cover. To run a Havok file in the game, you need to call it via a script; when calling a Havok file, you use both the file name and the module name. A single Havok file can contain multiple modules, which means the same file can be used for different purposes within a game. However, I recommend using multiple Havok files—each containing a single module—rather than creating one large file; the examples I provide will also follow this single-module approach. While you are free to include multiple modules, keep in mind that you can only call one module at a time when running the file.
#### 4.1.2. Parts and Surfaces:
This is where things get interesting; it is very important to understand this part. 3D models in a Havok file can be created using either "surfaces" or "parts"; these are the fundamental building blocks within such files. You use these surfaces or parts to develop elements like collision geometry and tank armor. So, what is the difference between a "part" and a "surface"? Models within a "part" must be convex, whereas there are no such restrictions for models under a "surface." However, you cannot create a physical model directly using surfaces (this is how Havok operates); this is why "regions" exist—you can think of them as mesh geometries that can contain multiple different types of surfaces. Therefore, you can represent regions using models and, while editing these models, assign tag IDs to the surfaces—thereby creating a region composed of those surfaces (this will be explained later). One might consider a "part" and a "region" to be on the same level, as both can be used directly as physical objects. Since the parts must be convex shapes, any indentations where the surface curves inward are automatically closed during export, as that is how Havok functions. An object that encompasses multiple part models is called a "compound"; it doesn't really serve much of a function. 


![Pasted image 20261128201232](images%20(readme)/Pasted%20image%2020261128201232.png)

Parts and regions are the most fundamental physical components; we can refer to both of them collectively as a "collision mesh." From this point forward, whenever I use the term "collision mesh," it could refer to either a part or a region, depending on the user's preference.

#### 4.1.3. Collision Mesh:
The collision mesh has position, posture, bone index, and mass. I've created the remaining parameters as profiles for easy reuse or automatic assignment. There's not much to say about the mass of the collision mesh. Its orientation and position are directly exported by considering the Havok armature in the Blender scene as the origin. This is important because if you're creating a Havok model based on a visual model in the scene, the visual armature and the Havok armature need to be in the same position and orientation (by visual armature I mean the sense root bone inside the visual). Otherwise, the collision mesh and the visual geometry may not overlap. (Generally, when the visual armature is imported, it is at the world origin, and the Havok armature created from scratch is also at the world origin, but these positions may change during subsequent positioning or tank imports, so please pay attention to this.) Collision meshes can have destruction or contact materials depending on the body (Body will be explained in section 4.1.4.) type they are used with. If these materials are controlled by the body, the profile in the collision mesh is not used during export; instead, the profile from the body is used. 

![Pasted image 20261128204051](images%20(readme)/Pasted%20image%2020261128204051.png)

ⓘ*If the collision mesh bone index set to -2, it will not bind to a visual model, allowing you to create invisible collision objects in the game.*
#### 4.1.4 Body:
It is a component that contains multiple collision meshes within the it(depending on the body type, it may only need to have one collision mesh) and provides the physical movement. A body is not an object but a container; it can hold a collision mesh (parts), regions (structures composed of surfaces), and a compound (a structure that combines multiple parts). Using multiple regions doesn't require a compound; it can be used if desired. The body is where complex structures are built, so if you've created the basic components (collision mesh), you can now control the physical behavior of these components by connecting them to the bodies. A body can have the following information (in addition to collision meshes):
- Body type 
- Mass (it can ignore the collision mesh mass inside and replace it with own mass) (on keyframed and dynamic body type)
- Initial velocity (both angular and linear) (on keyframed, dynamic and fracture body type)
- Fracture Connections (Only in fracture body type)
- Motion profiles (on keyframed, dynamic and fracture body type)
- Contact material (on static, dynamic and keyframed body type)
By learning about body types and their characteristics, you will have learned the basics of the Pro Havok editor; all that remains is to learn how to use the UI. There are 4 body types.

![Pasted image 20261129011057](images%20(readme)/Pasted%20image%2020261129011057.png)
##### Static Body:

This is the simplest type of body; it can contain multiple collision meshes, but only one of those collision meshes can bind to the visual bone. Therefore, I recommend using only one visual collision mesh within a body. You can also use invisible collision meshes if you wish (bone index -2 means invisible collision mesh). Used in static Havok files, such as tank hulls (armor) and terrain. Any object in the world (such as broken fence segments—i.e., dynamic bodies) cannot move a static model; it simply remains where it is. If the server hadn't disrupted synchronization, it's highly likely that if you placed a static Havok object in front of a tank, the tank would collide with it and stop moving. Static bodies possess only a "contact material" property, as physics calculations are performed based on the materials of the objects in contact—for instance, a tank might not slide on an icy surface because, while the surface (static) has low friction, the tank's tracks (It is not dynamic, but for the sake of this example, it could be considered as such) have high friction.

![700](Gifs/10.gif)

*In the GIF, a visual model with a "fracture body" component is placed on top of a static, invisible body that remains suspended in mid-air.*
##### Keyframed Body:
A keyframed body, much like a static body, is not affected by external forces acting upon it; however, it can exert forces on the objects around it (Other static and keyframed bodies do not affect each other). A keyframed body can have an additional motion profile (which overrides most other properties) as well as an initial velocity (both linear and angular); it maintains this motion until it ceases to exist.

![700](Gifs/11.gif)
*In the GIF, a model with a dynamic body is created on a static, invisible surface; it is then pushed across this surface using a keyframed body (which features a collision mesh significantly larger than the model's visual representation).*
##### Dynamic Body:
Just as a static body is similar to a keyframed body, a dynamic body is similar to a fracture body. This is a body type created and automatically exported by the Easy Mode. The objects created here are bodies that interact with one another and their environment—whether through static, keyframed, or even fracture-based collision models—and they possess properties such as bouncing. In a dynamic body, just as with static and keyframed bodies, it can be attached to only a single visual bone the other bones become invisible. If you want to create multiple dynamic objects, you need to create multiple bodies; by creating multiple bodies, you can assign different initial velocities. The example is illustrated in the GIFs for the dynamic body and the static body (a "fracture body" was used in the static body example; however, once this body fractures, it behaves like a dynamic body).

##### Fracture Body:
The fracture body is the only body type capable of displaying a model that involves multiple bones. Within a fractured body, collision meshes that are in contact with one another—based on their specific destruction material properties and individual masses—can separate upon impact, subsequently behaving as independent dynamic bodies. To summarize, a dynamic body that initially moves as a single piece (you can manually or automatically configure which parts are connected and which are independent) can upon a sufficiently intense collision (determined by material settings) break apart into multiple dynamic bodies, each moving independently thereafter. Using this body, one can create some quite interesting Havok models for instance, a cube that can be pushed around by tanks; however, if a tank strikes the cube at high speed or pins it against a wall, the cube could break apart into pieces. The example is shown in the GIF within the static body.

#### 4.1.5 Conditions:
Once you have created a Havok file, the naming and structure of the visual file it uses are important; otherwise, you will not be able to run your Havok file via a script. File names and locations should be as follows:

![Pasted image 20261129005828](images%20(readme)/Pasted%20image%2020261129005828.png)

For the visual file, there is a specific constraint: the model must be skinned, there should be no "loose" bones (excluding the scene root), and all vertices must be bound to bones. Furthermore, no bone should be a child of another bone. To avoid issues with inverse transforms during export, it is recommended that all bones be positioned at the same location as the scene root. You are not required to use the name "blend bone."

✅Correct example:

![Pasted image 20261128231001](images%20(readme)/Pasted%20image%2020261128231001.png)

❌Incorrect example:

![Pasted image 20261128231033](images%20(readme)/Pasted%20image%2020261128231033.png)
### 4.2. PRO Mode:
Create a new Havok armature in the scene using Shift+A

![Pasted image 20261128232341](images%20(readme)/Pasted%20image%2020261128232341.png)

Select the Havok armature from the Outliner and expand the Havok Pro section in the N-panel.

![Pasted image 20261128232436](images%20(readme)/Pasted%20image%2020261128232436.png)

If necessary, import your visual model into Blender as well (this is needed for adjusting its position and shape). I will use surfaces, parts, and compounds for give an example. Let's start by creating a part.
![Pasted image 20261128232925](images%20(readme)/Pasted%20image%2020261128232925.png)

Let’s give the created part the appropriate shape by editing it in either Edit Mode or Object Mode. Since I am using parts, the areas that are recessed (sunken inward) will be filled in before export.I am also adjusting the bone index and mass.

![Pasted image 20261128233259](images%20(readme)/Pasted%20image%2020261128233259.png)

I am creating and attaching new material profiles

![Pasted image 20261128233615](images%20(readme)/Pasted%20image%2020261128233615.png)

I am creating a static part and a compound; I will move these two parts into the compound.

![639](Gifs/12.gif)

I will create a new region and attach the second lid to it

![Pasted image 20261128234427](images%20(readme)/Pasted%20image%2020261128234427.png)

You cannot view regions and surfaces at the same time; you can use the overlay option for this.

![Pasted image 20261128234534](images%20(readme)/Pasted%20image%2020261128234534.png)

Now we can bring our physics system to life. 

![Pasted image 20261128235000](images%20(readme)/Pasted%20image%2020261128235000.png)

Set the initial properties of dynamic parts

![Pasted image 20261128235238](images%20(readme)/Pasted%20image%2020261128235238.png)

Let’s determine the constant speed for the keyframed body

![Pasted image 20261128235531](images%20(readme)/Pasted%20image%2020261128235531.png)

You can assign tag IDs to surfaces in edit mode

![Pasted image 20261128235708](images%20(readme)/Pasted%20image%2020261128235708.png)

![Pasted image 20261128235736](images%20(readme)/Pasted%20image%2020261128235736.png)

like this

![Pasted image 20261128235811](images%20(readme)/Pasted%20image%2020261128235811.png)

By pressing the space bar, you can only see the effect of the initial speed you set in the blender. 

![700](Gifs/14.gif)

->Creating a fracture in Pro mode will be explained in a video later.
### 4.3. Easy Mode:
In Easy mode, both the visual and Havok files are automatically generated, unnecessary bones and vertices are removed, and you don't have to create a custom model; however, you can only create dynamic models. Make sure the model you're using Easy mode on is skinned.
![Pasted image 20261129000823](images%20(readme)/Pasted%20image%2020261129000823.png)
In pose mode, select the bone you want to dynamically create and use the havok panel that appears in the n panel. You can only use Easy Mode once for a visual model; create separate Havok files for more dynamic models from same visual file (in easy mode).

![Pasted image 20261129001640](images%20(readme)/Pasted%20image%2020261129001640.png)

You can set the module name, Havok material, and other settings here, and preview them by pressing the space bar.

![Pasted image 20261129001857](images%20(readme)/Pasted%20image%2020261129001857.png)

With the relevant visual model selected for export, use File->Export->BigWorld Dynamic Visual Export.

![Pasted image 20261129002025](images%20(readme)/Pasted%20image%2020261129002025.png)

![700](Gifs/13.gif)

*The physics weren't very realistic because I didn't properly adjust my Havok model, but you can make it more accurate by changing the model's shape in edit mode or object mode.*
## 5. Editing Textures (Material controls have changed):
After importing your model, while in object mode, select the part of the tank whose textures you want to edit, go to Texture Paint in the top menu, and paint directly from the UV map on the left or from the tank on the right. Currently, it supports editing AM, GMM, and ANM maps; this may be improved in the future. All texture formats in the game are now supported, and there shouldn't be any export errors (all texture formats are in the code, but I haven't been able to test them all, so please report any errors you find). The only possible difference will be between the Blender rendering and the in-game visuals, as the purpose of textures can change depending on the shaders used. Currently, I've improved the export of normal tank and lighting shaders (other models appear similar to the game, but their animations and animation textures aren't directly imported for editing, for example, the existing heat map texture that makes Ares' cannon glow red when it fires). As explained below, you can see in the game that the green channel of the GMM provides metallic scratches and the red channel provides roughness (my shader code currently cannot reflect the roughness provided by the red channel in Blender). Any changes you make to the AM file will appear in the game as is.

**TEXTURE EDITING** --**VIDEO**--
[![700](https://img.youtube.com/vi/wcC8BO9sDYM/0.jpg)](https://youtu.be/wcC8BO9sDYM)
As you can see in the Video, you can provide transparency to the model by using the red channel of the ANM file, if it is being used. You can enable the red channel of the ANM files by adding a value node to the "BW BOOL PARAMETERS" parameters, naming it alphaTestEnable, and setting its value to 1.0 (to see the effect, directly link the ANM's red channel to Principled BSDF alpha), or by adding a string parameter named: bw_bool_alphaTestEnable to the custom prop section of the material using that texture and writing true inside it. If there is a parameter representing the custom prop section in the shading part, the shading node will be effective; otherwise, the custom prop section will be effective.
/---------------------------------------------------------------------------------------

## 6. Editing Bones (Still same at 3.0):
 First of all, in order to work with any model, the model's mesh must be inside an armature, and the node at the highest hierarchy must be named Scene Root. Therefore, it is recommended to import and modify a pre-existing model. An array represents a file (meaning a file can contain multiple meshes). As far as I know, there is currently no mesh limit. If your model becomes invisible after exporting, it is related to the shader you are using and the bw_renderSet_tawso value. Instead of changing it in the .visual file (if you are creating a model from scratch in Blender, you should create this yourself; its name is bw_renderSet_tawso and its type is Boolean), you can directly change it in the custom prop section of the relevant mesh and see its effect in the game (remember, if you don't enter this parameter, the code will use the value from the scan data by default).

![Pasted image 20260703002205](images%20(readme)/Pasted%20image%2020260703002205.png)


The GIF below is 7.30 minutes long, so you might want to refresh the site to watch it from the beginning. It's so long because I'm explaining weight painting. In summary, when you paint vertex groups, their names must absolutely include BlendBone. After painting the vertex groups, you need to add the bones to which these vertices will be attached. These bones must have the same name as the vertex groups and must be a child (within/subgroup) of the Scene Root. If you want one bone to move with another, for example: If I were to place another movable model on top of the existing model (double-barreled gun), I would need to assign another bone as a child to 1_BlendBone, which is the bone of the original model. If I did this, the new object on top of the gun would move with the gun.

**ADDING BONE TO THE MODEL** --**VIDEO**--
[![700](https://img.youtube.com/vi/GtIkKuneeGE/0.jpg)](https://youtu.be/GtIkKuneeGE)

To perform the test I did in exposure mode, the mesh needs to have the Armature Modifier. Normally you don't need to do this, but as I said at the beginning, if you're building the structure from scratch, you'll have to add it yourself.

![Pasted image 20260703014435](images%20(readme)/Pasted%20image%2020260703014435.png)

I didn't do a very good job with the bone painting(vertex weight painting) because it was just an example to illustrate; I'm sure you can do it much better than me. In the GIF below, I exported the model to the game using quick export and demonstrated its reaction in-game by moving the bone with a simple script I wrote. As you can see below, I made two mistakes. I didn't set the Tawso parameter to true, so the tank's turret didn't appear initially in the game. This is because when I converted a previously static turret model to a skinned shader, the Tawso parameter needs to be true. This isn't a bug; if you don't change the shader from its original state, you won't encounter this problem. The second issue is that I didn't perform a reverse transform. Because I didn't perform a reverse transform, the model should normally be corrupted during export, but my export code solves this problem. If you rotate only the bone in transitional areas (like the area above the cables in my example), such as the 40%a or 60%b bone connection, you will experience problems.

**ROTATIONAL AXIS TEST AND BONE MOVEMENT CODE** --**VIDEO**--
[![700](https://img.youtube.com/vi/ZZrc6C_isZM/0.jpg)](https://youtu.be/ZZrc6C_isZM)

The movement in the x-y-z axes in Blender is the same as the movement in the game (without reverse transformations and rotations (rotation wouldn't be a problem if there weren't transition zones; for example, in my case, only the wires of the weapon are damaged, not the body and tips)). If I had done the bone staining correctly (without the transition), the flexibility of the cable during rotations would have been more realistic.

 **TESTING WITHOUT ROTATION AXIS** --**VIDEO**--
[![700](https://img.youtube.com/vi/VHPU0T6ZnWE/0.jpg)](https://youtu.be/VHPU0T6ZnWE)

I haven't yet found a solution for the reverse transform, but I plan to in the future. I'll probably create something like a reverse transformation system for bones called BlendBoneR.
/---------------------------------------------------------------------------------------

## 7. Full Tank Export (Still same at 3.0) 

![Pasted image 20260703030807](images%20(readme)/Pasted%20image%2020260703030807.png)

If you're exporting an entire tank, you might want to change the LOD settings (for example, if you change the LOD1 model, auto-export will export it to LOD2 if you don't make any changes). You can select which LOD you're exporting from these settings, and if you're not exporting the last LOD (i.e., there's a higher LOD), you can select the "There Is a Parent LOD" option to adjust the range at which the currently exported LOD is valid. If you're exporting the last LOD, meaning the model will no longer change with distance, don't select the "There Is a Parent LOD" option. If you don't want to deal with LODs at all, turn off the "Export With LODs" option. Doing so will make the model look the same at all distances, but it may cause a drop in FPS (since the model you changed will be the same for enemies and teammates, they will also be without LODs).

Additionally, there's an advanced overrides panel at the bottom; I strongly advise against using it because it will give the same properties (like shaders) to all the tank's model files. If you do this, the tank's gun might not be exported with a skin, in which case there will be no recoil animation when firing. You should use these options during manual model export; I'll explain them later.

![Pasted image 20260703031827](images%20(readme)/Pasted%20image%2020260703031827.png)

Files and textures are automatically exported to the game's res_mods folder. The export path is set according to the location you entered in the bw_export_base_path section (e.g. vehicles/american/A179_Black_Rock/normal/), and the folders are created accordingly.
/---------------------------------------------------------------------------------------

## 8. Manual Export and Vertex Colors (Still same at 3.0)
Currently, all models that can be imported can be exported except for minor errors during export, but since I haven't fully coded the shaders in Blender yet, you may not get the exact same look as in the game. This is because the node connections of the shaders are very variable; for example, the weapon skin added for Tier 11 tanks (I will give an example of this later) moves on its own due to the wind. My code makes node connections like GMM AM, but the vertex colors in this file affect the movement of the vertices, so a special node structure needs to be created. (The appearance is the same as in the game, but the ripple effect is not yet simulated with shaders in Blender. (I created a special folder for shaders; if you want to help me improve the code, you can write and share code that makes node connections for a specific shader, because there are 170 different shaders for models in the game, but about 30-40 of them have different properties)). I made node connections for the lighting models; don't forget to select the lighting option in manual export, this is a template. You can also edit the vertex colors in the lighting models and change the parameters in the shading section. There's a big visual difference compared to the previous version because I adjusted the light shader, but for now I'm ignoring parameters like double-sided (you can change the parameter, it won't make a difference in Blender but it will in the game).

**LIGHT MODELS** --**VIDEO**--
[![700](https://img.youtube.com/vi/kCu0mZIoNOQ/0.jpg)](https://youtu.be/kCu0mZIoNOQ)

What I mean by "Vertex format" is that it modifies both the .visual file and the contents of the packaged file (primitives_processed). If your model has vertex color, the color data will be written to the .primitives file, even if it's in a standard tank or under simple lighting.

![Pasted image 20260703120544](images%20(readme)/Pasted%20image%2020260703120544.png)

If the location where you export the file is a tool location within Resmods, the texture and model files will be automatically located and their file paths will be written. However, if you export to a different folder, you will need to change the file path within the .model file, and the texture files will also be exported to the same folder as the model. Therefore, changing a texture can affect other models in the game; you can try renaming it to ensure it only affects your model. You can create very creative mods with scripts; for example, the normal wind-affected area I created on Ares, as well as the sagging fabric areas of a bony model, can be done with the modeling knowledge and complex scripts I've described so far. (I'll explain the wind-affected static model later.)


**AN EXAMPLE (Still same at 3.0)** --**VIDEO**--
[![700](https://img.youtube.com/vi/lD4EDpiWikk/0.jpg)](https://youtu.be/lD4EDpiWikk)

Now I will explain the models affected by wind, using a gun sleeve as an example. Vertex colors determine which areas will be affected, while animation parameters provide information on how much the wind will cause the waves to ripple. As far as I know, currently only the first two of the four parameters (vector4) are functional.

**WIND-SENSITIVE FABRIC (Still same at 3.0)** --**VIDEO**--
[![700](https://img.youtube.com/vi/xsNcdiITQSg/0.jpg)](https://youtu.be/xsNcdiITQSg)

Currently, my addon has some features that aren't working correctly, like .eff, and .vfx files. I'm not planning on improving these further because Blender doesn't seem to be a suitable environment for it (simulating what a shader does with geometry nodes causes extremely low FPS in Blender). I recommend using Unified Editor for improving these things; maybe I can improve the .vfx part more, but I don't know about the others. Another feature I haven't mentioned is using Blender within World of Tanks. I developed this, but it's incomplete because I couldn't transfer the Blender controls (keyboard) from the game to Blender. I mirrored the Blender window to the game using DirectX hooking, but since this project isn't finished, I won't share the DLL code yet, so don't use the WotLiveSandBox button (under the window menu) in Blender.

**OTHERS** --**VIDEO**--
[![700](https://img.youtube.com/vi/uqZqjg9y53s/0.jpg)](https://youtu.be/uqZqjg9y53s)
## 9. Wwise Editor(Added in 3.0):
It can be used in both prefab and .seq files (to add audio to animations), or it can directly create, import, and export .bnk files. A tree structure was used to make the structure understandable. You can create a new bnk file with Shift+A or import a sound bank or BNK file from the game (importing a file from the game might slow down Blender if it's too large). Seq and prefab have bnk creation menus; they use the Wwise editor. In the Wwise editor, you can add and delete logic, and add sound for selected logic from the AUDIO section. If you don't want to deal with the tree, you can automatically create the tree using ready-made profiles (presets) (you need to add the sounds first).

![Pasted image 20261124212651](images%20(readme)/Pasted%20image%2020261124212651.png)

With the BNK containers selected, you can use "File -> Export -> BNK," or you can perform an export directly from the editor menu in N.Make sure the names you give to events don't conflict with those in the game.

![Pasted image 20261124212816](images%20(readme)/Pasted%20image%2020261124212816.png)

## 10. **Chassis Editor (Added in 3.0):**
Still in the development phase (DEV)
   
## 11. **Creating animations (.anim_processed and .seq and .prefab)(Added in 3.0):**

You can create an `anim_processed` file by performing animation directly in Blender while the bones of a skinned model are selected. While in Pose mode, if you add keyframes on the timeline using the 'I' key and apply transformations—such as position, rotation, and scale—to the bones, these can be exported as 'anim_processed'. It will be explained in detail in the video. (A detailed explanation has not yet been prepared)

prefabs Still in the development phase (DEV)

Please note that this addon is still under development and still contains bugs. If you report them, I will try to fix them, but most of the bugs stem from attempts to automatically configure .visual settings. If you have any questions, you can reach me on Discord for a faster response. (wot0139)

Good luck with your project!
