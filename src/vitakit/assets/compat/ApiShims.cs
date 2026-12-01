using System;
using System.Collections.Generic;
using UnityEngine;
using UnityEngine.Experimental.Rendering;
using UnityEngine.Rendering;
using UnityEngine.UI;
using Object = UnityEngine.Object;

// Unity 2019-2022 types and members that 2018.2 lacks, by the naming convention in Compat2018.cs. A shim is used
// only where a game's code calls what 2018.2 lacks, so the set is the ports' union. Members a port implements with
// its own code (UnityEngine_Component, UnityEngine_GameObject and Unity_Profiling_ProfilerMarker are partial) stay
// in its part. Unity 5's members are in ApiShimsUnity5.cs.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class UnityEngine_Texture
    {
        // Unity 2018 has no readable flag; reading a non-readable texture throws.
        public static bool get_isReadable(Texture texture)
        {
            var texture2D = texture as Texture2D;
            if (texture2D == null) return false;
            try { texture2D.GetPixel(0, 0); return true; }
            catch (UnityException) { return false; }
        }

        public static int get_mipmapCount(Texture texture)
        {
            var texture2D = texture as Texture2D;
            return texture2D != null ? texture2D.mipmapCount : 1;
        }
    }

    // .NET Standard 2.1 overloads the 2018.2 class libraries lack.
    public static class System_String
    {
        public static string[] Split(string text, char separator, StringSplitOptions options)
        {
            return text.Split(new[] { separator }, options);
        }

        public static string[] Split(string text, string separator, StringSplitOptions options)
        {
            return text.Split(new[] { separator ?? "" }, options);
        }

        public static string Trim(string text, char trimChar) { return text.Trim(trimChar); }
        public static string TrimStart(string text, char trimChar) { return text.TrimStart(trimChar); }
        public static string TrimEnd(string text, char trimChar) { return text.TrimEnd(trimChar); }
        public static string TrimStart(string text) { return text.TrimStart(); }
        public static string TrimEnd(string text) { return text.TrimEnd(); }
        public static bool StartsWith(string text, char value) { return text.Length > 0 && text[0] == value; }
        public static bool EndsWith(string text, char value) { return text.Length > 0 && text[text.Length - 1] == value; }
        public static bool Contains(string text, char value) { return text.IndexOf(value) >= 0; }
    }

    public static class UnityEngine_Application
    {
        public static void Quit(int exitCode) { Application.Quit(); }
        public static string get_consoleLogPath() { return ""; }

        // Application.focusChanged (2018.3): the PS Vita's app never loses focus while it runs; the Input System
        // only uses it to reset devices on focus changes.
        static Action<bool> focusListeners;
        public static void add_focusChanged(Action<bool> value) { focusListeners += value; }
        public static void remove_focusChanged(Action<bool> value) { focusListeners -= value; }

        // The Input System takes the player's focus once at start (Application.isFocused, false that early on the
        // PS Vita) and then follows focusChanged, which nothing raises here: it dropped every event as the game's
        // without focus. The engine side (InputNative) raises it once, focused, at its first update.
        internal static void RaiseFocusChanged(bool focused)
        {
            Action<bool> listeners = focusListeners;
            if (listeners != null) listeners(focused);
        }
    }

    public static class UnityEngine_AssetBundle
    {
        public static void set_memoryBudgetKB(uint value) { }
    }

    public static partial class UnityEngine_Component
    {
        public static bool TryGetComponent<T>(Component component, out T found)
        {
            found = component.GetComponent<T>();
            return found != null && !found.Equals(null);
        }

        public static bool TryGetComponent(Component component, Type type, out Component found)
        {
            found = component.GetComponent(type);
            return found != null;
        }
    }

    public static partial class UnityEngine_GameObject
    {
        public static bool TryGetComponent<T>(GameObject gameObject, out T found)
        {
            found = gameObject.GetComponent<T>();
            return found != null && !found.Equals(null);
        }
    }

    // A shader keyword by name: 2018.2 has only global and material keywords by name.
    public struct UnityEngine_Rendering_LocalKeyword
    {
        readonly string keyword;
        public UnityEngine_Rendering_LocalKeyword(Shader shader, string name) { keyword = name; }
        public string name { get { return keyword; } }
        internal string Name { get { return keyword; } }
    }

    public static class UnityEngine_Material
    {
        public static void SetKeyword(Material material, ref UnityEngine_Rendering_LocalKeyword keyword, bool value)
        {
            if (value) material.EnableKeyword(keyword.Name);
            else material.DisableKeyword(keyword.Name);
        }

        // TMP tells materials apart by this; the instance id does that for the materials it compares.
        public static int ComputeCRC(Material material) { return material.GetInstanceID(); }
    }

    public enum UnityEngine_Rendering_VertexAttribute
    {
        Position = 0, Normal = 1, Tangent = 2, Color = 3, TexCoord0 = 4, TexCoord1 = 5, TexCoord2 = 6, TexCoord3 = 7,
        TexCoord4 = 8, TexCoord5 = 9, TexCoord6 = 10, TexCoord7 = 11, BlendWeight = 12, BlendIndices = 13,
    }

    public static class UnityEngine_Mesh
    {
        // 2018.2 uploads a mesh when its data is set; nothing is left to mark.
        public static void MarkModified(Mesh mesh) { }

        public static bool HasVertexAttribute(Mesh mesh, UnityEngine_Rendering_VertexAttribute attribute)
        {
            switch (attribute)
            {
                case UnityEngine_Rendering_VertexAttribute.Position: return mesh.vertexCount > 0;
                case UnityEngine_Rendering_VertexAttribute.Normal: return mesh.normals.Length > 0;
                case UnityEngine_Rendering_VertexAttribute.Tangent: return mesh.tangents.Length > 0;
                case UnityEngine_Rendering_VertexAttribute.Color: return mesh.colors32.Length > 0;
                case UnityEngine_Rendering_VertexAttribute.TexCoord0: return mesh.uv.Length > 0;
                case UnityEngine_Rendering_VertexAttribute.TexCoord1: return mesh.uv2.Length > 0;
                case UnityEngine_Rendering_VertexAttribute.TexCoord2: return mesh.uv3.Length > 0;
                case UnityEngine_Rendering_VertexAttribute.TexCoord3: return mesh.uv4.Length > 0;
                case UnityEngine_Rendering_VertexAttribute.BlendWeight:
                case UnityEngine_Rendering_VertexAttribute.BlendIndices: return mesh.boneWeights.Length > 0;
                default: return false;
            }
        }

        public static void SetUVs(Mesh mesh, int channel, Vector4[] uvs) { mesh.SetUVs(channel, new List<Vector4>(uvs)); }
        public static void SetUVs(Mesh mesh, int channel, Vector2[] uvs) { mesh.SetUVs(channel, new List<Vector2>(uvs)); }
        public static void SetUVs(Mesh mesh, int channel, Vector3[] uvs) { mesh.SetUVs(channel, new List<Vector3>(uvs)); }

        public static void SetIndices(Mesh mesh, List<int> indices, MeshTopology topology, int submesh, bool calculateBounds, int baseVertex)
        {
            mesh.SetIndices(indices.ToArray(), topology, submesh, calculateBounds, baseVertex);
        }
    }

    public static class UnityEngine_QualitySettings
    {
        public static RenderPipelineAsset get_renderPipeline() { return null; }
        public static void set_renderPipeline(RenderPipelineAsset value) { }
    }

    public static class UnityEngine_Experimental_Rendering_RenderPipelineAsset
    {
        public static Material get_defaultMaterial(RenderPipelineAsset asset) { return asset.GetDefaultMaterial(); }
    }

    public static class UnityEngine_TouchScreenKeyboard
    {
        public static bool get_isInPlaceEditingAllowed() { return false; }
    }

    public static class UnityEngine_UI_RectMask2D
    {
        // Softness and padding came with Unity 2019; the mask clips at its rectangle.
        public static void set_padding(RectMask2D mask, Vector4 value) { }
    }

    public static class UnityEngine_WaitForSecondsRealtime
    {
        // 2018.2 keeps the time to wait until in a private field; 2020 made the duration settable.
        static readonly System.Reflection.FieldInfo until = typeof(WaitForSecondsRealtime).GetField("waitTime",
            System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Public);

        public static void set_waitTime(WaitForSecondsRealtime wait, float value)
        {
            until.SetValue(wait, Time.realtimeSinceStartup + value);
        }
    }

    public static class UnityEngine_UI_VertexHelper
    {
        // SFB's uGUI sets every vertex's uv1 to a Vector4 (UIPixelate's pixel grid). 2018.2 keeps
        // uv1 as a Vector2, so zw go in uv2, which the UIPixelate shader reads (shader_rules
        // VERTEX_INPUT_FIXES) and the canvases pass (asset_rules.canvas_channel_overlay). Not the
        // tangent: canvases batch normals and tangents as directions, transformed with the element.
        static UIVertex vertex;

        public static void SetUV1(VertexHelper helper, Vector4 uv1)
        {
            for (int i = 0; i < helper.currentVertCount; i++)
            {
                helper.PopulateUIVertex(ref vertex, i);
                vertex.uv1 = new Vector2(uv1.x, uv1.y);
                vertex.uv2 = new Vector2(uv1.z, uv1.w);
                helper.SetUIVertex(vertex, i);
            }
        }
    }

    // Unity.Profiling markers (TextMeshPro's): the 2018.2 player has no profiler to report to. Partial: a port with a
    // ProfilerCategory shim of its own adds the constructor that takes one.
    public partial struct Unity_Profiling_ProfilerMarker
    {
        public Unity_Profiling_ProfilerMarker(string name) { }
        public void Begin(UnityEngine.Object contextUnityObject, string unused) { }
        public void Begin() { }
        public void Begin(Object contextUnityObject) { }
        public void End() { }
    }

    // Rewired's raw input forwarding, for Windows only.
    public static class UnityEngine_Windows_Input
    {
        public static void ForwardRawInput(IntPtr rawInputHeaderIndices, IntPtr rawInputDataIndices, uint indicesCount, IntPtr rawInputData, uint rawInputDataSize) { }
    }

    // Unity 2019.1 gave Selectable a Selected state of its own (a colour, sprite and animation trigger). 2018.2's
    // selected look is the highlighted one, which the game sets as well, so the Selected values are dropped.
    public static class UnityEngine_UI_ColorBlock
    {
        public static void set_selectedColor(ref ColorBlock block, Color value) { }
    }

    public static class UnityEngine_UI_SpriteState
    {
        public static void set_selectedSprite(ref SpriteState state, Sprite value) { }
    }

    public static class UnityEngine_UI_AnimationTriggers
    {
        public static void set_selectedTrigger(AnimationTriggers triggers, string value) { }
    }

    // Selectable.allSelectableCount and AllSelectablesNoAlloc (2019.1): 2018.2 has the list itself.
    public static class UnityEngine_UI_Selectable
    {
        public static int get_allSelectableCount() { return Selectable.allSelectables.Count; }

        public static int AllSelectablesNoAlloc(Selectable[] selectables)
        {
            var all = Selectable.allSelectables;
            int count = Math.Min(selectables.Length, all.Count);
            for (int i = 0; i < count; i++) selectables[i] = all[i];
            return count;
        }
    }
}
