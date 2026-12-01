using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Text;
using UnityEngine;
using UnityEngine.SceneManagement;

// KitCompat's start (Install: every module's defaults and flags) and the measurement probe, which is off
// unless a -kit-* flag is given (on the PS Vita, in ux0:data/kit/args.txt; see ProbeFiles). Each of
// Diag's own flags has a line in CoreHelp. Heartbeats go to the player log as "HEARTBEAT key=value ...", for
// tools to read.
// The port's part of the class (partial) installs its modules and adds its flags, frame work and heartbeat fields
// through the Port* methods below, each called at one point of the probe's own steps; a port without a part gets the
// probe alone. The optional modules (Clock, PowerWatch, Gc, Prof, Phases, ...) are installed and read from there.
//   VITAKIT_STALL_LOG_DIRECT   the stall dump's last line goes straight into the PS Vita's log file (ProbeFiles.Direct),
//                              not through Debug.Log: a hung main thread may hold a lock Unity's logging needs
//   VITAKIT_HEARTBEAT_PERCENTILES  the heartbeat's p50= and p90= frame times (ms) and over33= (the share of frames
//                              that missed 30 fps)
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public partial class Diag : MonoBehaviour
    {
        static readonly System.Globalization.CultureInfo Inv = System.Globalization.CultureInfo.InvariantCulture;

        // The PS Vita's free memory readers (none on other players): name -> UnityEngine.PSVita.Diagnostics method.
        static readonly KeyValuePair<string, MethodInfo>[] FreeMemory = FindFreeMemory();

        static KeyValuePair<string, MethodInfo>[] FindFreeMemory()
        {
            Type diagnostics = AppDomain.CurrentDomain.GetAssemblies()
                .Select(a => a.GetType("UnityEngine.PSVita.Diagnostics", false)).FirstOrDefault(t => t != null);
            if (diagnostics == null) return new KeyValuePair<string, MethodInfo>[0];
            return new[] { "LPDDR", "CDRAM", "PHYSCONT" }
                .Select(n => new KeyValuePair<string, MethodInfo>("free" + n, diagnostics.GetMethod("GetFreeMemory" + n, BindingFlags.Static | BindingFlags.Public)))
                .Where(p => p.Value != null).ToArray();
        }
        // The PS Vita's free LPDDR, CDRAM or PHYSCONT in MB (-1 where the player has no reader).
        internal static double FreeMB(string which)
        {
            foreach (KeyValuePair<string, MethodInfo> free in FreeMemory)
                if (free.Key == "free" + which) return Convert.ToInt64(free.Value.Invoke(null, null)) / 1048576.0;
            return -1;
        }

        // "freeLPDDR=… freeCDRAM=… MB" for other modules' log lines (the memory while a level loads in one frame).
        internal static string FreeMemoryText()
        {
            var parts = new List<string>();
            foreach (KeyValuePair<string, MethodInfo> reader in FreeMemory)
            {
                try
                {
                    parts.Add(reader.Key + "=" + (Convert.ToInt64(reader.Value.Invoke(null, null)) / 1048576.0).ToString("F1", Inv));
                }
                catch (Exception)
                {
                }
            }
            return string.Join(" ", parts.ToArray()) + " MB";
        }

        // The probe's own flags (-kit-help logs them); a port with flags of its own gives the whole text (PortHelp).
        const string CoreHelp =
            "-kit-scene <name>       load this scene (a build scene's name) 2 s after the first scene loaded\n" +
            "-kit-heartbeat <s>      every s seconds, log frame times, GC and memory, visible renderers and lights\n" +
            "-kit-quit-after <s>     quit s seconds after the probe starts\n" +
            "-kit-shot <s> <path>    save a screenshot s seconds after the last scene load\n" +
            "-kit-shots <s> <prefix> [after]  a screenshot every s seconds, <prefix>-<seconds>.png, from after seconds on (default 0),\n" +
            "                         for what a run shows over time (each takes ~0.6 s on the PS Vita)\n" +
            "-kit-no-vsync           vSyncCount 0 and no frame cap, for unsynchronized frame times\n" +
            "-kit-visible-top        with -kit-heartbeat, the visible renderers by name and sorting layer (KIT_VISIBLE), and\n" +
            "                         the screen they cover by name, layer and shader (KIT_COVER; cover= is the sum)\n" +
            "-kit-input-log          each joystick button Unity reports pressed or released (KIT_INPUT)\n" +
            "-kit-mute               no sound (AudioListener.volume 0, kept there), for test runs on a PC in use\n" +
            "-kit-load-priority <p>  low|belownormal|normal|high: Application.backgroundLoadingPriority\n" +
            "-kit-stall-dump <s>     crash the player when a frame has taken s seconds, for a core dump with the main thread's stack\n" +
            "-kit-stall-after <t>    with -kit-stall-dump, only frames that start t seconds or more after startup (skips earlier stalls)\n" +
            "-kit-stall-from render  with -kit-stall-dump, time from just before the engine renders (Application.onBeforeRender), not\n" +
            "                         from Diag's Update: a dump some ms later samples the rendering, not the next frame's scripts\n" +
            "-kit-find <regex> <s>   s seconds after each scene load, log every renderer (active or not) whose hierarchy path matches\n" +
            "                         the regex: active, enabled, isVisible, bounds, mesh, materials and shaders (KIT_FIND), for\n" +
            "                         what looks missing in play";

        // The port's hooks. Static ones run from Install and the frame's timing; the others on the probe's object.
        // Install, first: the port's modules (Guard each), before the probe's flags are read.
        static partial void PortModules();
        // Install, after the probe's flags (only when a -kit-* flag is given): the port's flags.
        static partial void PortFlags();
        // The -kit-help text: the port's whole text in place of CoreHelp.
        static partial void PortHelp(ref string help);
        // The bytes allocated so far (the heartbeat's allocKBs; 0 without it).
        static partial void PortAllocated(ref long bytes);
        // Start, after the probe's start line.
        partial void PortStart();
        // Each scene load, before its KIT_DIAG line (resets) and after it.
        partial void PortSceneLoaded(Scene scene);
        partial void PortSceneLogged(Scene scene);
        // Update: after the frame's timing is marked; after the input log; whether -kit-scene may load now; the load
        // itself (handled: the port loaded it); each frame's time (ms, by the wall clock); before and after -kit-find;
        // -kit-quit-after's quit (handled: the port quit), and just before Application.Quit.
        partial void PortFrameMarked(float now);
        partial void PortInputLogged(float now);
        partial void PortSceneReady(float now, ref bool ready);
        partial void PortLoadScene(string scene, ref bool handled);
        partial void PortFrame(float now, float delta);
        partial void PortHeartbeatChecked(float now);
        partial void PortUpdate(float now);
        partial void PortUpdateLate(float now);
        partial void PortQuit(float now, ref bool handled);
        partial void PortQuitting();
        // -kit-find: each matching renderer, before its KIT_FIND line.
        static partial void PortFound(Renderer renderer, string path);
        // -kit-input-log: before the joystick buttons, and after them (the game's own input).
        static partial void PortInputStart();
        static partial void PortInput();
        // The heartbeat: its fields after worst= (frame-time statistics), the lines logged right after it, and the
        // reports after KIT_VISIBLE and KIT_COVER (Prof's, Phases', the port's).
        partial void PortBeat(StringBuilder line, float now);
        partial void PortBeatLogged(float now);
        partial void PortBeatReports(float now);

        static string HelpText()
        {
            string help = CoreHelp;
            PortHelp(ref help);
            return help;
        }

        static long Allocated()
        {
            long bytes = 0;
            PortAllocated(ref bytes);
            return bytes;
        }

        static string[] args;
        static string sceneToLoad;
        static float heartbeat, quitAfter = -1f, shotAfter = -1f;
        static string shotPath, shotsPrefix;
        static float shotsEvery = -1f, lastShots, shotsAfter;
        static bool noVsync, mute, visibleTop, inputLog;
        static System.Text.RegularExpressions.Regex findPattern;
        static float findAfter = -1f;
        static float stallDump = -1f, stallAfter;
        static volatile float frameStartTime;  // realtimeSinceStartup at frameStartTicks
        static readonly System.Diagnostics.Stopwatch clock = System.Diagnostics.Stopwatch.StartNew();
        static long frameStartTicks;

        float started, lastBeat, lastLoad, worst;
#if VITAKIT_HEARTBEAT_PERCENTILES
        // The frame times since the last heartbeat: its p50= and p90= (ms) and over33= (the share of frames that
        // missed 30 fps, the second vblank).
        static readonly List<float> deltas = new List<float>();
#endif
        int frames, collections;
        long allocated;
        double frameSum;
        bool shotTaken, sceneRequested, found;

        // KitCompat's start: every module's defaults (the PS Vita's among them) and flags, then the probe's
        // own. Each module on its own: one that throws (a flag it can't read) is logged and the rest go on.
        [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.AfterSceneLoad)]
        static void Install()
        {
            args = ProbeFiles.Args;
            PortModules();
            // -kit-load-priority low|belownormal|normal|high: the main thread's time per frame for finishing
            // asynchronous loads (Application.backgroundLoadingPriority; an experiment, the game's own unless given).
            Guard("LoadPriority", a =>
            {
                string priority = KitFlags.Value(a, "-kit-load-priority");
                if (priority == null) return;
                Application.backgroundLoadingPriority = priority == "low" ? ThreadPriority.Low : priority == "belownormal" ? ThreadPriority.BelowNormal
                    : priority == "high" ? ThreadPriority.High : ThreadPriority.Normal;
                Debug.Log("KIT_DIAG backgroundLoadingPriority " + Application.backgroundLoadingPriority);
            });
            // Who ends the player, with the stack of the call: a quit the logs would otherwise not explain.
            Application.quitting += () => Debug.Log("KIT_QUIT at " + Time.realtimeSinceStartup.ToString("F2", Inv) + " s, frame " +
                                                    Time.frameCount + "\n" + Environment.StackTrace);
            AppDomain.CurrentDomain.UnhandledException += (sender, e) => Debug.Log("KIT_UNHANDLED " + e.ExceptionObject);
            if (!args.Any(a => a.StartsWith("-kit-"))) return;
            sceneToLoad = KitFlags.Value(args, "-kit-scene");
            heartbeat = KitFlags.Number(args, "-kit-heartbeat", 0f);
            quitAfter = KitFlags.Number(args, "-kit-quit-after", -1f);
            shotAfter = KitFlags.Number(args, "-kit-shot", -1f);
            shotPath = KitFlags.Word(args, "-kit-shot", 2);
            shotsEvery = KitFlags.Number(args, "-kit-shots", -1f);
            shotsPrefix = KitFlags.Word(args, "-kit-shots", 2);
            shotsAfter = KitFlags.NumberAt(args, "-kit-shots", 3, 0f);
            noVsync = KitFlags.Has(args, "-kit-no-vsync");
            visibleTop = KitFlags.Has(args, "-kit-visible-top");
            inputLog = KitFlags.Has(args, "-kit-input-log");
            mute = KitFlags.Has(args, "-kit-mute");
            if (mute) AudioListener.volume = 0f;
            string find = KitFlags.Value(args, "-kit-find");
            if (find != null)
            {
                findPattern = new System.Text.RegularExpressions.Regex(find);
                findAfter = KitFlags.NumberAt(args, "-kit-find", 2, 5f);
            }
            PortFlags();
            StartStallWatch(args);
            stallFromRender = KitFlags.Value(args, "-kit-stall-from") == "render";
            if (stallFromRender) Application.onBeforeRender += MarkFrameStart;
            if (KitFlags.Has(args, "-kit-help")) Debug.Log("KIT_DIAG flags:\n" + HelpText());
            var probe = new GameObject("KitDiag");
            DontDestroyOnLoad(probe);
            probe.AddComponent<Diag>();
        }

        internal static void Guard(string module, Action install)
        {
            try
            {
                install();
            }
            catch (Exception exception)
            {
                Debug.LogError("KIT_INSTALL_FAIL " + module + ": " + exception);
            }
        }

        static void Guard(string module, Action<string[]> install)
        {
            Guard(module, () => install(args));
        }

        // -kit-stall-dump's watcher, from Install, or earlier from a port's hook (ProbeFiles' PortLogOpen, before the
        // first scene loads, so it also covers that load); once. With StallFromStart (a port sets it before), the
        // frame's timing starts then rather than at the first Update.
        static bool stallWatching;
        internal static bool StallFromStart;

        internal static void StartStallWatch(string[] args)
        {
            if (stallWatching) return;
            stallDump = KitFlags.Number(args, "-kit-stall-dump", -1f);
            stallAfter = KitFlags.Number(args, "-kit-stall-after", 0f);
            if (stallDump <= 0f) return;
            stallWatching = true;
            if (StallFromStart && System.Threading.Interlocked.Read(ref frameStartTicks) == 0)
                System.Threading.Interlocked.Exchange(ref frameStartTicks, Math.Max(1L, clock.ElapsedTicks));
            new System.Threading.Thread(WatchForStall) { IsBackground = true, Name = "KitStallWatch" }.Start();
        }

        // -kit-stall-dump: a frame that never ends in the logs (the PS Vita's 40-60 s frames after a
        // scene load) can't say what it spends its time on, and the console has no sampling profiler.
        // Crashing the player mid-frame leaves a core dump with every thread's stack, the main
        // thread's among them (vita.py crashes --pull --thread main).
        static void WatchForStall()
        {
            while (true)
            {
                System.Threading.Thread.Sleep(Math.Max(10, Math.Min(250, (int)(stallDump * 250f))));  // a quarter of the limit: short stalls too
                long started = System.Threading.Interlocked.Read(ref frameStartTicks);
                if (started == 0) continue;
                double seconds = (clock.ElapsedTicks - started) / (double)System.Diagnostics.Stopwatch.Frequency;
                if (seconds < stallDump || frameStartTime < stallAfter) continue;
#if VITAKIT_STALL_LOG_DIRECT
                // Not Debug.Log: a hung main thread may hold a lock Unity's logging needs.
                ProbeFiles.Direct("KIT_STALL_DUMP a frame has taken " + seconds.ToString("F1") + " s: crashing for a dump");
#else
                Debug.Log("KIT_STALL_DUMP a frame has taken " + seconds.ToString("F1") + " s: crashing for a dump");
#endif
                ProbeFiles.Flush(3000);  // the queued lines, before the crash loses them
                System.Runtime.InteropServices.Marshal.WriteInt32(new IntPtr(16), 0);  // unmapped: a data abort
                Environment.FailFast("KitCompat stall dump");
            }
        }

        void Start()
        {
            started = lastBeat = lastLoad = Time.realtimeSinceStartup;
            collections = GC.CollectionCount(0);
            allocated = Allocated();
            SceneManager.sceneLoaded += (scene, mode) =>
            {
                lastLoad = Time.realtimeSinceStartup;
                shotTaken = false;
                found = false;
                PortSceneLoaded(scene);
                Debug.Log("KIT_DIAG scene loaded " + scene.name + " (" + mode + ") at " + lastLoad.ToString("F2", Inv) + " s");
                PortSceneLogged(scene);
            };
            Debug.Log("KIT_DIAG started: " + string.Join(" ", args.Where(a => a.StartsWith("-kit-")).ToArray()));
            PortStart();
        }

        static float lastUpdateAt = -1f;
        static Diag probe;
        internal static MonoBehaviour Host { get { return probe; } }

        // A screenshot of the frame as shown (-kit-shot, -kit-pad-press's shot, -kit-ab). On the PS Vita
        // ScreenCapture writes nothing (and vitacompanion's screenshot can run out of memory), so there the
        // frame is read back at its end and saved as a PNG (960x544 RGB, about 1.5 MB while it is made).
        internal static void Shot(string path)
        {
            if (Application.platform != RuntimePlatform.PSP2 || probe == null) ScreenCapture.CaptureScreenshot(path);
            else probe.StartCoroutine(SaveFrame(path));
        }

        static System.Collections.IEnumerator SaveFrame(string path)
        {
            yield return new WaitForEndOfFrame();
            var picture = new Texture2D(Screen.width, Screen.height, TextureFormat.RGB24, false);
            try
            {
                picture.ReadPixels(new Rect(0, 0, Screen.width, Screen.height), 0, 0, false);
                picture.Apply(false);
                System.IO.File.WriteAllBytes(path, picture.EncodeToPNG());
            }
            catch (Exception exception)
            {
                Debug.Log("KIT_DIAG screenshot " + path + " failed: " + exception.Message);
            }
            Destroy(picture);
        }

        void Awake()
        {
            probe = this;
        }

        static bool stallFromRender;

        // The main thread's last frame and its start, realtimeSinceStartup (ProbeFiles' -kit-alive).
        internal static volatile int LastFrame;
        internal static float LastFrameAt { get { return frameStartTime; } }

        static void MarkFrameStart()
        {
            LastFrame = Time.frameCount;
            frameStartTime = Time.realtimeSinceStartup;
            System.Threading.Interlocked.Exchange(ref frameStartTicks, clock.ElapsedTicks);
        }

        void Update()
        {
            if (!stallFromRender) MarkFrameStart();
            float now = Time.realtimeSinceStartup;
            PortFrameMarked(now);
            if (mute) AudioListener.volume = 0f;  // the game sets it from its sound settings
            if (noVsync)
            {
                QualitySettings.vSyncCount = 0;
                Application.targetFrameRate = -1;
            }
            if (inputLog) LogInput();
            PortInputLogged(now);
            bool sceneReady = sceneToLoad != null && !sceneRequested && now - lastLoad >= 2f;
            if (sceneReady) PortSceneReady(now, ref sceneReady);
            if (sceneReady)
            {
                sceneRequested = true;
                bool loaded = false;
                PortLoadScene(sceneToLoad, ref loaded);
                if (!loaded)
                {
                    Debug.Log("KIT_DIAG loading " + sceneToLoad);
                    SceneManager.LoadScene(sceneToLoad);
                }
            }
            // By the wall clock: Time.unscaledDeltaTime is clamped to maximumDeltaTime (-kit-physics-cap).
            float delta = lastUpdateAt >= 0f ? (now - lastUpdateAt) * 1000f : Time.unscaledDeltaTime * 1000f;
            lastUpdateAt = now;
            frames++;
            frameSum += delta;
            if (delta > worst) worst = delta;
#if VITAKIT_HEARTBEAT_PERCENTILES
            deltas.Add(delta);
#endif
            PortFrame(now, delta);
            if (heartbeat > 0f && now - lastBeat >= heartbeat) Beat(now);
            PortHeartbeatChecked(now);
            if (shotsEvery > 0f && shotsPrefix != null && now - started >= shotsAfter && now - lastShots >= shotsEvery)
            {
                lastShots = now;
                string path = shotsPrefix + "-" + ((int)(now - started)).ToString("D4") + ".png";
                Shot(path);
                Debug.Log("KIT_DIAG screenshot " + path);
            }
            if (shotAfter >= 0f && !shotTaken && shotPath != null && now - lastLoad >= shotAfter)
            {
                shotTaken = true;
                Shot(shotPath);
                Debug.Log("KIT_DIAG screenshot " + shotPath);
            }
            PortUpdate(now);
            if (findPattern != null && !found && now - lastLoad >= findAfter)
            {
                found = true;
                FindRenderers();
            }
            PortUpdateLate(now);
            if (quitAfter >= 0f && now - started >= quitAfter)
            {
                bool quit = false;
                PortQuit(now, ref quit);
                if (!quit)
                {
                    Debug.Log("KIT_DIAG quitting");
                    PortQuitting();
                    Application.Quit();
                }
            }
        }

        // -kit-find: the renderers whose hierarchy path matches, whatever their state.
        static void FindRenderers()
        {
            int count = 0;
            foreach (Renderer renderer in Resources.FindObjectsOfTypeAll<Renderer>())
            {
                if (!renderer.gameObject.scene.IsValid()) continue;  // assets and prefabs
                string path = Hierarchy.Full(renderer.transform);
                if (!findPattern.IsMatch(path)) continue;
                PortFound(renderer, path);
                count++;
                var line = new StringBuilder("KIT_FIND ").Append(path).Append(" [").Append(renderer.gameObject.scene.name).Append("]")
                    .Append(" active=").Append(renderer.gameObject.activeInHierarchy ? 1 : 0)
                    .Append(" enabled=").Append(renderer.enabled ? 1 : 0)
                    .Append(" visible=").Append(renderer.isVisible ? 1 : 0)
                    .Append(" layer=").Append(renderer.gameObject.layer)
                    .Append(" bounds=").Append(renderer.bounds.center.ToString("F2")).Append(renderer.bounds.size.ToString("F2"));
                var spriteRenderer = renderer as SpriteRenderer;
                if (spriteRenderer != null)
                {
                    Sprite sprite = spriteRenderer.sprite;
                    line.Append(" sprite=").Append(sprite == null ? "none" : sprite.name + "@" + (sprite.texture == null ? "?" : sprite.texture.name) +
                        sprite.rect.ToString("F0") + " verts=" + sprite.vertices.Length)
                        .Append(" draw=").Append(spriteRenderer.drawMode).Append(" size=").Append(spriteRenderer.size.ToString("F1"))
                        .Append(" scale=").Append(renderer.transform.lossyScale.ToString("F2"));
                }
                MeshFilter filter = renderer.GetComponent<MeshFilter>();
                if (filter != null)
                {
                    Mesh mesh = filter.sharedMesh;
                    line.Append(" mesh=").Append(mesh == null ? "none" : mesh.name + "(" + mesh.vertexCount + "v," + mesh.subMeshCount + "sub)");
                }
                foreach (Material material in renderer.sharedMaterials)
                    line.Append(" mat=").Append(material == null ? "none" : material.name + "/" + (material.shader == null ? "none" : material.shader.name)
                        + "/q" + material.renderQueue + (material.HasProperty("_Color") ? "/" + material.color.ToString("F2") : ""));
                Debug.Log(line.ToString());
            }
            Debug.Log("KIT_FIND " + count + " renderers match " + findPattern);
        }

        // -kit-input-log: each joystick button Unity reports pressed or released (KeyCode.JoystickButton0-19:
        // Unity's own numbering), as KIT_INPUT lines; the port adds the game's own input (its actions).
        static void LogInput()
        {
            PortInputStart();
            for (int i = 0; i < 20; i++)
            {
                var key = (KeyCode)((int)KeyCode.JoystickButton0 + i);
                if (Input.GetKeyDown(key)) Debug.Log("KIT_INPUT down " + key);
                if (Input.GetKeyUp(key)) Debug.Log("KIT_INPUT up " + key);
            }
            PortInput();
        }

        // The share of the screen a world-space box covers, clipped to the screen (1: all of it).
        static float ScreenShare(Camera view, Bounds bounds)
        {
            Vector3 a = view.WorldToScreenPoint(bounds.min), b = view.WorldToScreenPoint(bounds.max);
            float width = Mathf.Min(Mathf.Max(a.x, b.x), Screen.width) - Mathf.Max(Mathf.Min(a.x, b.x), 0f);
            float height = Mathf.Min(Mathf.Max(a.y, b.y), Screen.height) - Mathf.Max(Mathf.Min(a.y, b.y), 0f);
            return width <= 0f || height <= 0f ? 0f : width * height / ((float)Screen.width * Screen.height);
        }

        void Beat(float now)
        {
            int gc = GC.CollectionCount(0);
            int visible = 0, renderers = 0, lit = 0;
            var lights = new Dictionary<LightType, int>();
            foreach (Light light in FindObjectsOfType<Light>())
            {
                if (!light.enabled || light.intensity <= 0f || !light.gameObject.activeInHierarchy) continue;
                lit++;
                int count;
                lights.TryGetValue(light.type, out count);
                lights[light.type] = count + 1;
            }
            var visibleByName = visibleTop ? new Dictionary<string, int>() : null;
            var coverByName = visibleTop ? new Dictionary<string, float>() : null;
            // Screen coverage: the visible renderers' screen areas (their bounds, clipped to the screen) over
            // the screen's, summed: how many times the GPU fills the screen with them, its fill-rate load.
            Camera view = Camera.main ?? (Camera.allCamerasCount > 0 ? Camera.allCameras[0] : null);
            float cover = 0f;
            foreach (Renderer renderer in FindObjectsOfType<Renderer>())
            {
                if (!renderer.enabled) continue;
                renderers++;
                if (!renderer.isVisible) continue;
                visible++;
                float area = view == null ? 0f : ScreenShare(view, renderer.bounds);
                cover += area;
                if (coverByName != null && area > 0f)
                {
                    Material material = renderer.sharedMaterial;
                    string coverKey = new string(renderer.name.Where(c => !char.IsDigit(c)).ToArray()).Replace(' ', '_') + "@" +
                                      renderer.sortingLayerName + "/" + (material == null || material.shader == null ? "none" : material.shader.name.Replace(' ', '_'));
                    float sum;
                    coverByName.TryGetValue(coverKey, out sum);
                    coverByName[coverKey] = sum + area;
                }
                if (visibleByName == null) continue;
                // By name, digits dropped ("Enemy12" and "Enemy3" together), with the sorting layer.
                string key = new string(renderer.name.Where(c => !char.IsDigit(c)).ToArray()).Replace(' ', '_') + "@" + renderer.sortingLayerName;
                int n;
                visibleByName.TryGetValue(key, out n);
                visibleByName[key] = n + 1;
            }
            var line = new StringBuilder("HEARTBEAT");
            line.Append(" t=").Append((now - started).ToString("F1", Inv));
            line.Append(" scene=").Append(SceneManager.GetActiveScene().name.Replace(' ', '_'));
            line.Append(" fps=").Append((frames / (now - lastBeat)).ToString("F1", Inv));
            line.Append(" ms=").Append((frameSum / Math.Max(frames, 1)).ToString("F2", Inv));
            line.Append(" worst=").Append(worst.ToString("F1", Inv));
#if VITAKIT_HEARTBEAT_PERCENTILES
            if (deltas.Count > 0)
            {
                deltas.Sort();
                int over = 0;
                foreach (float d in deltas) if (d > 34f) over++;
                line.Append(" p50=").Append(deltas[deltas.Count / 2].ToString("F1", Inv));
                line.Append(" p90=").Append(deltas[Math.Min(deltas.Count - 1, deltas.Count * 9 / 10)].ToString("F1", Inv));
                line.Append(" over33=").Append((100.0 * over / deltas.Count).ToString("F0", Inv)).Append('%');
            }
#endif
            PortBeat(line, now);
            line.Append(" cover=").Append(cover.ToString("F2", Inv));
            line.Append(" gc=").Append(gc - collections);
            line.Append(" heapMB=").Append((GC.GetTotalMemory(false) / 1048576.0).ToString("F1", Inv));
            // Allocated per second, the heartbeat's own lines among it (some KB; the port's count, PortAllocated).
            long nowAllocated = Allocated();
            line.Append(" allocKBs=").Append(((nowAllocated - allocated) / 1024.0 / (now - lastBeat)).ToString("F0", Inv));
            // The PS Vita's free memory (UnityEngine.PSVita.Diagnostics, kept by link.xml; read by reflection, as
            // KitCompat is built for Windows too): main memory, video memory (CDRAM) and physically contiguous.
            foreach (KeyValuePair<string, MethodInfo> free in FreeMemory)
                line.Append(' ').Append(free.Key).Append("MB=").Append((Convert.ToInt64(free.Value.Invoke(null, null)) / 1048576.0).ToString("F1", Inv));
            line.Append(" renderers=").Append(renderers).Append(" visible=").Append(visible);
            // The sources Unity's audio update goes through each frame (AudioManager::Update): all, enabled, playing.
            int sources = 0, enabledSources = 0, playing = 0;
            foreach (AudioSource source in FindObjectsOfType<AudioSource>())
            {
                sources++;
                if (!source.enabled) continue;
                enabledSources++;
                if (source.isPlaying) playing++;
            }
            line.Append(" audioSources=").Append(sources).Append('/').Append(enabledSources).Append('/').Append(playing);
            line.Append(" lights=").Append(lit);
            foreach (KeyValuePair<LightType, int> pair in lights) line.Append(' ').Append(pair.Key).Append('=').Append(pair.Value);
            Debug.Log(line.ToString());
            PortBeatLogged(now);
            if (visibleByName != null)
                Debug.Log("KIT_VISIBLE " + string.Join(" ", visibleByName.OrderByDescending(p => p.Value).Take(16).Select(p => p.Key + "=" + p.Value).ToArray()));
            if (coverByName != null)
                Debug.Log("KIT_COVER " + string.Join(" ", coverByName.OrderByDescending(p => p.Value).Take(16)
                    .Select(p => p.Key + "=" + p.Value.ToString("F2", Inv)).ToArray()));
            PortBeatReports(now);
            lastBeat = now;
            frames = 0;
            frameSum = 0;
            worst = 0f;
#if VITAKIT_HEARTBEAT_PERCENTILES
            deltas.Clear();
#endif
            collections = gc;
            allocated = Allocated();
        }
    }

}
