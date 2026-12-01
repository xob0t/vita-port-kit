using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using UnityEngine;
using UnityEngine.SceneManagement;

// -kit-census <s> [top]: every s seconds, what is loaded (KIT_CENSUS): the textures, audio clips and meshes in
// memory with an estimate of their size, by type, and the largest top of each (default 12). A release player
// can't ask the profiler what an object takes (Profiler.GetRuntimeMemorySizeLong is 0 there), so the sizes are
// from the objects themselves: a texture's pixels in its format with its mip chain, a clip's samples as HEVAG
// (4 bits a sample; PCM and streamed clips noted), a mesh's vertices and indices. Unity's memory overview only
// gives allocator totals. Diag's install calls Install (a port's hook).
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class Census
    {
        static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
        static float every = -1f;
        static int top = 12;

        public static void Install(string[] args)
        {
            every = KitFlags.Number(args, "-kit-census", -1f);
            if (every <= 0f) return;
            top = (int)KitFlags.NumberAt(args, "-kit-census", 2, 12f);
            bool started = false;
            SceneManager.sceneLoaded += (scene, mode) =>
            {
                MonoBehaviour host = Diag.Host;
                if (started || host == null) return;
                started = true;
                host.StartCoroutine(Run());
            };
        }

        static IEnumerator Run()
        {
            while (true)
            {
                float next = Time.realtimeSinceStartup + every;
                while (Time.realtimeSinceStartup < next) yield return null;
                try
                {
                    Log();
                }
                catch (Exception exception)
                {
                    Debug.Log("KIT_CENSUS failed: " + exception.Message);
                }
            }
        }

        static float BitsPerPixel(TextureFormat format)
        {
            switch (format)
            {
                case TextureFormat.DXT1: case TextureFormat.PVRTC_RGB4: case TextureFormat.PVRTC_RGBA4: case TextureFormat.ETC_RGB4: return 4;
                case TextureFormat.PVRTC_RGB2: case TextureFormat.PVRTC_RGBA2: return 2;
                case TextureFormat.DXT5: case TextureFormat.Alpha8: return 8;
                case TextureFormat.RGBA4444: case TextureFormat.ARGB4444: case TextureFormat.RGB565: return 16;
                case TextureFormat.RGB24: return 24;
                case TextureFormat.RGBAHalf: return 64;
                case TextureFormat.RGBAFloat: return 128;
                default: return 32;
            }
        }

        static long TextureBytes(Texture texture)
        {
            var t2 = texture as Texture2D;
            if (t2 != null) return (long)(t2.width * (long)t2.height * BitsPerPixel(t2.format) / 8 * (t2.mipmapCount > 1 ? 4.0 / 3 : 1));
            var rt = texture as RenderTexture;
            if (rt != null) return rt.width * (long)rt.height * (rt.format == RenderTextureFormat.RGB565 ? 2 : 4) + (rt.depth > 0 ? rt.width * (long)rt.height * 4 : 0);
            return texture.width * (long)texture.height * 4;
        }

        static long ClipBytes(AudioClip clip, out string note)
        {
            note = clip.loadType == AudioClipLoadType.Streaming ? " stream" : clip.loadType == AudioClipLoadType.DecompressOnLoad ? " pcm" : "";
            if (clip.loadType == AudioClipLoadType.Streaming) return 0;
            if (clip.loadState != AudioDataLoadState.Loaded) { note += " unloaded"; return 0; }
            long samples = clip.samples * (long)clip.channels;
            return clip.loadType == AudioClipLoadType.DecompressOnLoad ? samples * 2 : samples / 2;
        }

        internal static bool Enabled { get { return every > 0f; } }

        internal static void Log()
        {
            var lines = new List<string>();
            var textures = Resources.FindObjectsOfTypeAll<Texture>().Select(t => new { t.name, bytes = TextureBytes(t), info = t.width + "x" + t.height + " " + (t is Texture2D ? ((Texture2D)t).format.ToString() : t.GetType().Name) }).ToList();
            var clips = Resources.FindObjectsOfTypeAll<AudioClip>().Select(c => { string note; long b = ClipBytes(c, out note); return new { c.name, bytes = b, info = c.length.ToString("F0", Inv) + "s " + c.channels + "ch" + note }; }).ToList();
            var meshes = Resources.FindObjectsOfTypeAll<Mesh>().Select(m => new { m.name, bytes = (long)m.vertexCount * 36 + (long)(m.isReadable ? m.vertexCount * 36 : 0), info = m.vertexCount + "v" + (m.isReadable ? " readable" : "") }).ToList();
            Func<long, string> mb = b => (b / 1048576.0).ToString("F1", Inv);
            lines.Add("KIT_CENSUS " + SceneManager.GetActiveScene().name + " at " + Time.realtimeSinceStartup.ToString("F1", Inv) + " s: textures " + textures.Count + " " + mb(textures.Sum(t => t.bytes)) +
                      " MB, clips " + clips.Count + " (" + clips.Count(c => c.bytes > 0) + " in memory) " + mb(clips.Sum(c => c.bytes)) + " MB, meshes " + meshes.Count + " " + mb(meshes.Sum(m => m.bytes)) + " MB");
            foreach (var t in textures.OrderByDescending(t => t.bytes).Take(top)) lines.Add("  tex " + mb(t.bytes) + " " + t.name + " " + t.info);
            foreach (var c in clips.OrderByDescending(c => c.bytes).Take(top)) lines.Add("  clip " + mb(c.bytes) + " " + c.name + " " + c.info);
            foreach (var m in meshes.OrderByDescending(m => m.bytes).Take(Math.Min(top, 6))) lines.Add("  mesh " + mb(m.bytes) + " " + m.name + " " + m.info);
            Debug.Log(string.Join("\n", lines.ToArray()));
        }
    }
}
