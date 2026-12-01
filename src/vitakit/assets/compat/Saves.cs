using System;
using System.IO;
using UnityEngine;

// Where the game keeps files. The PS Vita player leaves Application.persistentDataPath empty, and the app's own folder
// is read-only: the rewriter (Redirect.cs) sends every persistentDataPath read here (PersistentDataPath), and a game's
// relative "Saves" folder literals (Folder, Prefix), and on the PS Vita they are the game's folder, ux0:data/<game>
// (the port's part of the class gives it: PortVitaFolder). File.Replace, which the PS Vita's IL2CPP can't do without
// a backup file, goes to Replace where a port's rewriter sends it. Desktop players keep the game's own paths. Also
// the clock save slots are dated by (Now, UtcNow).
//   -kit-data <folder>   a test run's saves and settings in a folder of their own, on any player
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static partial class Saves
    {
        // The game's folder on the PS Vita, ux0:data/<game>: the port's (PortVitaFolder), else the probe's folder.
        static partial void PortVitaFolder(ref string folder);
        static string vitaFolder;
        static readonly object replaceGate = new object();

        static string GameFolder
        {
            get
            {
                if (vitaFolder == null)
                {
                    string folder = null;
                    PortVitaFolder(ref folder);
                    vitaFolder = folder ?? ProbeFiles.Folder;
                }
                return vitaFolder;
            }
        }

        static bool Desktop
        {
            get
            {
                switch (Application.platform)
                {
                    case RuntimePlatform.WindowsPlayer:
                    case RuntimePlatform.OSXPlayer:
                    case RuntimePlatform.LinuxPlayer:
                    case RuntimePlatform.WindowsEditor:
                    case RuntimePlatform.OSXEditor:
                    case RuntimePlatform.LinuxEditor:
                        return true;
                    default:
                        return false;
                }
            }
        }

        // The "Saves" literal.
        public static string Folder()
        {
            if (Desktop && KitFlags.Value(ProbeFiles.Args, "-kit-data") == null) return "Saves";
            string folder = PersistentDataPath() + "/Saves";
            Directory.CreateDirectory(folder);
            return folder;
        }

        // The "Saves/" literal.
        public static string Prefix()
        {
            return Folder() + "/";
        }

        public static string PersistentDataPath()
        {
            // -kit-data <folder>: a test run's saves and settings in a folder of their own.
            string data = KitFlags.Value(ProbeFiles.Args, "-kit-data");
            if (data != null)
            {
                Directory.CreateDirectory(data);
                return data;
            }
            string path = Application.persistentDataPath;
            if (Desktop || !string.IsNullOrEmpty(path)) return path;
            Directory.CreateDirectory(GameFolder);
            return GameFolder;
        }

        // File.Replace. The PS Vita's IL2CPP (os/PSP2/File.cpp, ReplaceFile) maps a null backup name to
        // "app0:/Media" and renames the destination onto it, which the read-only app folder refuses
        // (UnauthorizedAccessException), so no setting or save was ever replaced. Keep the previous contents
        // in the backup or a temporary file until the replacement succeeds.
        public static void Replace(string source, string destination, string backup)
        {
            Replace(source, destination, backup, false);
        }

        public static void Replace(string source, string destination, string backup, bool ignoreMetadataErrors)
        {
            if (Desktop)
            {
                File.Replace(source, destination, backup, ignoreMetadataErrors);
                return;
            }
            lock (replaceGate)
            {
                for (int attempt = 0; ; attempt++)
                {
                    try
                    {
                        ReplaceVita(source, destination, backup);
                        return;
                    }
                    catch (IOException e)
                    {
                        // DataSaver deletes the destination after its last IOException. Retry here so
                        // a sustained I/O failure leaves the previous save in place.
                        if (attempt >= 5) throw new InvalidOperationException("File.Replace failed for " + destination, e);
                        System.Threading.Thread.Sleep(40);
                    }
                }
            }
        }

        static void ReplaceVita(string source, string destination, string backup)
        {
            if (!File.Exists(source)) throw new FileNotFoundException("File.Replace: no source file", source);
            if (!File.Exists(destination)) throw new FileNotFoundException("File.Replace: no destination file", destination);

            bool temporary = string.IsNullOrEmpty(backup);
            string previous = backup;
            if (temporary)
            {
                string stem = destination + ".kit-previous";
                previous = stem;
                for (int i = 1; File.Exists(previous) || Directory.Exists(previous); i++)
                    previous = stem + i.ToString(System.Globalization.CultureInfo.InvariantCulture);
            }
            else if (File.Exists(previous))
            {
                File.Delete(previous);
            }

            File.Move(destination, previous);
            try
            {
                File.Move(source, destination);
            }
            catch
            {
                try { File.Move(previous, destination); }
                catch (Exception e) { Debug.LogWarning("KIT_SAVES previous file retained at " + previous + ": " + e.Message); }
                throw;
            }
            if (temporary)
            {
                try { File.Delete(previous); }
                catch (Exception e) { Debug.LogWarning("KIT_SAVES could not remove " + previous + ": " + e.Message); }
            }
        }

        // DateTime.Now and DateTime.UtcNow: the rewriter sends every read in the game's assemblies here.
        // The PS Vita's IL2CPP leaves GetSystemTimeAsFileTime unimplemented (libil2cpp os/PSP2/Time.cpp),
        // so both said 1 January 1601 there, and every save slot showed "1/1/1601". A file's
        // modification time is right on the console (sceIoGetstat, UTC), so the clock is a file
        // written in the saves folder plus a stopwatch since. The console's time zone is out of
        // reach, so Now is UTC too (with Kind Utc).
        // Other players read the system clock as before.
        // The stopwatch is the process's time (IL2CPP's PSP2 GetTicks100NanosecondsMonotonic is
        // sceKernelGetProcessTime), which stands still while the console sleeps: on it alone a save after a
        // night's sleep would be dated the evening before. The file is written again on each call that isn't part
        // of a burst (calls are rare: the log's start, each save), and when the file's time is ahead of the clock
        // by over 2 s the clock moves on to it. It only moves forward, so the slots' times keep their order
        // (Continue takes the latest). The re-read doesn't wait on the process's time, which the sleep doesn't add
        // to (a save soon after waking would keep the old date).
        public static DateTime Now()
        {
#if KIT_VITA
            return VitaUtcNow();
#else
            return DateTime.Now;
#endif
        }

        public static DateTime UtcNow()
        {
#if KIT_VITA
            return VitaUtcNow();
#else
            return DateTime.UtcNow;
#endif
        }

#if KIT_VITA
        static readonly object clockGate = new object();
        static System.Diagnostics.Stopwatch sinceStart;
        static DateTime start;
        static TimeSpan lastRead, lastCall;
        static bool clockFailed, rereadFailed;
        // A call within Burst of the process's time after the one before is part of a burst (a save
        // asks Now and UtcNow together; a caller that asks every frame): it reads the file only
        // ReadEvery after the last read, so such a caller writes the card at most every 10 s. A call
        // after a pause, the sleep's included (the player has to wake the console and get to a save),
        // reads it at once.
        static readonly TimeSpan ReadEvery = TimeSpan.FromSeconds(10), Burst = TimeSpan.FromSeconds(1), Slack = TimeSpan.FromSeconds(2);

        // The console's clock (UTC), from a file's modification time.
        static DateTime FileTime()
        {
            Directory.CreateDirectory(GameFolder);
            string file = GameFolder + "/clock";
            File.WriteAllBytes(file, new byte[1]);
            return DateTime.SpecifyKind(File.GetLastWriteTimeUtc(file), DateTimeKind.Utc);
        }

        static DateTime VitaUtcNow()
        {
            lock (clockGate)
            {
                if (sinceStart == null && !clockFailed)
                {
                    try
                    {
                        start = FileTime();
                        sinceStart = System.Diagnostics.Stopwatch.StartNew();
                        lastRead = lastCall = TimeSpan.Zero;
                    }
                    catch (Exception e)
                    {
                        clockFailed = true;
                        Debug.Log("KIT_CLOCK no file time for the date (" + e.GetType().Name + ": " + e.Message + ")");
                    }
                }
                if (sinceStart == null) return DateTime.UtcNow;
                TimeSpan elapsed = sinceStart.Elapsed;
                bool apart = elapsed - lastCall >= Burst;
                lastCall = elapsed;
                if (apart || elapsed - lastRead >= ReadEvery)
                {
                    lastRead = elapsed;
                    try
                    {
                        TimeSpan behind = FileTime() - (start + elapsed);
                        if (behind > Slack)
                        {
                            start += behind;  // the console slept: the stopwatch left that time out
                            Debug.Log("KIT_CLOCK " + behind.TotalSeconds.ToString("F0") + " s the stopwatch missed (the console slept): clock moved on");
                        }
                    }
                    catch (Exception e)
                    {
                        // The stopwatch's time stands; the next call apart from this one, or after ReadEvery, tries again.
                        if (!rereadFailed) Debug.Log("KIT_CLOCK file time failed (" + e.GetType().Name + ": " + e.Message + "): the stopwatch's time");
                        rereadFailed = true;
                    }
                }
                return start + sinceStart.Elapsed;
            }
        }
#endif
    }
}
