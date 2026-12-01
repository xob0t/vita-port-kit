using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Reflection;
using UnityEngine;
using UnityEngine.SceneManagement;

// -kit-gpu-bisect <s>: what each camera and image effect costs a frame. s seconds after a scene loads, the
// cameras are listed (KIT_BISECT_CAMERA: depth, target, clear flags, HDR, MSAA and image effects), then the frame
// time is measured with everything on, and again with each camera, each image effect (a component on a camera
// with OnRenderImage) and finally every camera turned off in turn (KIT_BISECT: off=<what> ms=<mean> saved=<ms>).
// The PS Vita has no GPU profiler a player can read. A scene loaded during a run restarts it there.
// -kit-gpu-bisect <s> probe starts it s seconds after the probe starts instead (StartFromProbe, from a port's Diag
// start hook), for a game whose levels load into one scene, so no scene load marks a level's start. It runs
// on Diag's probe (a static class: no new MonoBehaviour, which only a full build could add).
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class GpuBisect
    {
        const float Settle = 1f, Measure = 2f;
        static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
        static float after = -1f;
        static bool fromProbe;

        public static void Install(string[] args)
        {
            after = KitFlags.Number(args, "-kit-gpu-bisect", -1f);
            if (after < 0f) return;
            if (KitFlags.Word(args, "-kit-gpu-bisect", 2) == "probe")
            {
                fromProbe = true;
                return;
            }
            Coroutine running = null;
            SceneManager.sceneLoaded += (scene, mode) =>
            {
                MonoBehaviour host = Diag.Host;  // Diag's probe, made by the time a scene loads after startup
                if (mode != LoadSceneMode.Single || host == null) return;
                if (running != null) host.StopCoroutine(running);
                running = host.StartCoroutine(Run(scene.name));
            };
        }

        // From Diag's Start, with probe: the run, which waits its s seconds itself.
        internal static void StartFromProbe()
        {
            if (fromProbe && Diag.Host != null) Diag.Host.StartCoroutine(Run("probe"));
        }

        static bool HasOnRenderImage(Type type)
        {
            for (; type != null && type != typeof(MonoBehaviour); type = type.BaseType)
                if (type.GetMethod("OnRenderImage", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly) != null)
                    return true;
            return false;
        }

        static IEnumerator Mean(float[] result)
        {
            float end = Time.realtimeSinceStartup + Settle;
            while (Time.realtimeSinceStartup < end) yield return null;
            int frames = 0;
            float start = Time.realtimeSinceStartup;
            while (Time.realtimeSinceStartup - start < Measure)
            {
                yield return null;
                frames++;
            }
            result[0] = (Time.realtimeSinceStartup - start) * 1000f / Math.Max(1, frames);
        }

        // KIT_BISECT_LAYER: per layer, the renderers enabled, visible (to any camera), their kinds and the
        // materials they draw with (distinct ones, and the most used); returns the layers with visible renderers,
        // most visible first.
        static List<int> Renderers(string scene)
        {
            var layers = new List<int>();
            Renderer[] all = UnityEngine.Object.FindObjectsOfType<Renderer>();
            foreach (IGrouping<int, Renderer> group in all.Where(r => r.enabled && r.gameObject.activeInHierarchy).GroupBy(r => r.gameObject.layer).OrderByDescending(g => g.Count(r => r.isVisible)))
            {
                Renderer[] visible = group.Where(r => r.isVisible).ToArray();
                var kinds = visible.GroupBy(r => r.GetType().Name).OrderByDescending(g => g.Count()).Select(g => g.Key + "=" + g.Count());
                var scripts = visible.SelectMany(r => r.GetComponents<MonoBehaviour>().Where(b => b != null).Select(b => b.GetType().Name).Distinct())
                                     .GroupBy(n => n).OrderByDescending(g => g.Count()).Take(6).Select(g => g.Key + "=" + g.Count());
                var materials = visible.Select(r => r.sharedMaterial).Where(m => m != null).GroupBy(m => m).OrderByDescending(g => g.Count()).ToArray();
                Debug.Log("KIT_BISECT_LAYER " + scene + " " + group.Key + " " + LayerMask.LayerToName(group.Key) + " enabled=" + group.Count() + " visible=" + visible.Length +
                          " materials=" + materials.Length + " kinds=[" + string.Join(", ", kinds.ToArray()) + "] scripts=[" + string.Join(", ", scripts.ToArray()) +
                          "] top=[" + string.Join(", ", materials.Take(5).Select(g => g.Key.name + "/" + (g.Key.shader != null ? g.Key.shader.name : "?") + "=" + g.Count()).ToArray()) + "]");
                if (visible.Length > 0) layers.Add(group.Key);
            }
            return layers;
        }

        // KIT_BISECT_SCRIPTS: the enabled behaviours with an Update, LateUpdate or FixedUpdate, by class, the most first:
        // each one is a call from the engine every frame.
        static readonly Dictionary<Type, bool> updates = new Dictionary<Type, bool>();

        static bool HasUpdate(Type type)
        {
            bool has;
            if (updates.TryGetValue(type, out has)) return has;
            for (Type t = type; t != null && t != typeof(MonoBehaviour) && !has; t = t.BaseType)
                foreach (string name in new[] { "Update", "LateUpdate", "FixedUpdate" })
                    if (t.GetMethod(name, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly, null, Type.EmptyTypes, null) != null)
                        has = true;
            updates[type] = has;
            return has;
        }

        static void Scripts(string scene)
        {
            MonoBehaviour[] all = UnityEngine.Object.FindObjectsOfType<MonoBehaviour>();
            var counted = all.Where(b => b != null && b.isActiveAndEnabled && HasUpdate(b.GetType())).GroupBy(b => b.GetType().Name)
                             .OrderByDescending(g => g.Count()).ToArray();
            Debug.Log("KIT_BISECT_SCRIPTS " + scene + " " + all.Length + " behaviours, " + counted.Sum(g => g.Count()) + " with updates: " +
                      string.Join(", ", counted.Take(50).Select(g => g.Key + "=" + g.Count()).ToArray()));
        }

        static IEnumerator Run(string scene)
        {
            float end = Time.realtimeSinceStartup + after;
            while (Time.realtimeSinceStartup < end) yield return null;
            Camera[] cameras = Camera.allCameras.OrderBy(c => c.depth).ToArray();
            var steps = new List<KeyValuePair<string, Action<bool>>>();
            foreach (Camera camera in cameras)
            {
                Camera c = camera;
                Behaviour[] effects = c.GetComponents<MonoBehaviour>().Where(b => b != null && b.enabled && HasOnRenderImage(b.GetType())).Cast<Behaviour>().ToArray();
                RenderTexture target = c.targetTexture;
                Debug.Log("KIT_BISECT_CAMERA " + scene + " " + c.name + " depth=" + c.depth.ToString(Inv) +
                          " target=" + (target == null ? "screen " + Screen.width + "x" + Screen.height : target.width + "x" + target.height + " " + target.format) +
                          " rect=" + c.rect + " clear=" + c.clearFlags + " mask=0x" + c.cullingMask.ToString("X") + " hdr=" + c.allowHDR +
                          " msaa=" + c.allowMSAA + " path=" + c.actualRenderingPath + " effects=[" + string.Join(", ", effects.Select(e => e.GetType().Name).ToArray()) + "]");
                steps.Add(new KeyValuePair<string, Action<bool>>("camera " + c.name, on => { if (c != null) c.enabled = on; }));
                foreach (Behaviour effect in effects)
                {
                    Behaviour e = effect;
                    steps.Add(new KeyValuePair<string, Action<bool>>(c.name + "." + e.GetType().Name, on => { if (e != null) e.enabled = on; }));
                }
            }
            steps.Add(new KeyValuePair<string, Action<bool>>("all cameras", on => { foreach (Camera c in cameras) if (c != null) c.enabled = on; }));
            // Each layer that has visible renderers, taken out of every camera's mask: what its renderers cost.
            int[] masks = cameras.Select(c => c.cullingMask).ToArray();
            foreach (int layer in Renderers(scene))
            {
                int bit = 1 << layer;
                steps.Add(new KeyValuePair<string, Action<bool>>("layer " + layer + " " + LayerMask.LayerToName(layer), on =>
                {
                    for (int i = 0; i < cameras.Length; i++)
                        if (cameras[i] != null) cameras[i].cullingMask = on ? masks[i] : masks[i] & ~bit;
                }));
            }
            Scripts(scene);
            // Each enabled canvas (UGUI) off: what PlayerUpdateCanvases and its drawing cost.
            foreach (Canvas canvas in UnityEngine.Object.FindObjectsOfType<Canvas>().Where(c => c.enabled && c.isRootCanvas))
            {
                Canvas c = canvas;
                Debug.Log("KIT_BISECT_CANVAS " + scene + " " + Hierarchy.Path(c.transform, 3) + " mode=" + c.renderMode + " graphics=" +
                          c.GetComponentsInChildren<UnityEngine.UI.Graphic>(false).Length + " camera=" + (c.worldCamera != null ? c.worldCamera.name : "-"));
                steps.Add(new KeyValuePair<string, Action<bool>>("canvas " + c.name, on => { if (c != null) c.enabled = on; }));
            }
            // The GPU a step slower: a frame that takes longer then waited on the GPU.
            steps.Add(new KeyValuePair<string, Action<bool>>("gpu 222->166 MHz (negative: GPU-bound)", on => Clock.SetGpu(on ? 222 : 166)));
            var mean = new float[1];
            yield return Mean(mean);
            float baseline = mean[0];
            Debug.Log("KIT_BISECT " + scene + " baseline ms=" + baseline.ToString("F1", Inv) + " (" + cameras.Length + " cameras, " + (steps.Count - 1 - cameras.Length) + " image effects)");
            foreach (KeyValuePair<string, Action<bool>> step in steps)
            {
                step.Value(false);
                yield return Mean(mean);
                step.Value(true);
                Debug.Log("KIT_BISECT " + scene + " off=" + step.Key + " ms=" + mean[0].ToString("F1", Inv) + " saved=" + (baseline - mean[0]).ToString("F1", Inv));
            }
            Debug.Log("KIT_BISECT " + scene + " done");
        }
    }
}
