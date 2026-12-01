using System;
using UnityEngine;

// The game's fullscreen and resolution calls (a first-run resolution pick, the options' screen
// settings), redirected here by the rewriter (Redirect.cs, ScreenCalls). They do what they did, except
// with -kit-windowed (run_player.py passes it): then the window stays a window, so a test run never
// takes over the PC's screen, whatever the game's saved display setting says. On the PS Vita they do
// nothing: its screen is 960x544.
// The cursor calls (Redirect.cs, CursorCalls, where a port's rewriter has them): a test player leaves the cursor alone
// (see LeaveCursor). VITAKIT_CURSOR_UNLOCK_WINDOWED: set_lockState sets CursorLockMode.None with -kit-windowed and
// the game's mode otherwise, on every player (an earlier rule, kept for the ports built with it).
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class Window
    {
        static bool? windowed;
        const int WindowWidth = 960, WindowHeight = 544;  // -kit-windowed: the PS Vita's screen

        static bool Windowed
        {
            get
            {
                if (windowed == null) windowed = KitFlags.Has(ProbeFiles.Args, "-kit-windowed");
                return windowed.Value;
            }
        }

        static bool Fixed { get { return Application.platform == RuntimePlatform.PSP2; } }

        public static void set_fullScreen(bool value)
        {
            if (Fixed) return;
            Screen.fullScreen = value && !Windowed;
        }

        public static void set_fullScreenMode(FullScreenMode value)
        {
            if (Fixed) return;
            Screen.fullScreenMode = Windowed ? FullScreenMode.Windowed : value;
        }

        public static void SetResolution(int width, int height, bool fullscreen)
        {
            if (Fixed) return;
            if (Windowed) Screen.SetResolution(WindowWidth, WindowHeight, false);
            else Screen.SetResolution(width, height, fullscreen);
        }

        public static void SetResolution(int width, int height, bool fullscreen, int preferredRefreshRate)
        {
            if (Fixed) return;
            if (Windowed) Screen.SetResolution(WindowWidth, WindowHeight, false);
            else Screen.SetResolution(width, height, fullscreen, preferredRefreshRate);
        }

        // Cursor.lockState and Cursor.visible (Redirect.cs, CursorCalls). A game that confines the cursor to the
        // window has Windows do it with ClipCursor for the whole session: a headless test player (-batchmode, its
        // window on a hidden desktop) or a -kit-windowed one would trap the PC user's mouse. Those leave the cursor
        // alone; so does the PS Vita, which has none.
        static bool? batch;

        static bool LeaveCursor
        {
            get
            {
                if (batch == null) batch = Array.IndexOf(Environment.GetCommandLineArgs(), "-batchmode") >= 0;
                return Fixed || batch.Value || Windowed;
            }
        }

        public static void set_lockState(CursorLockMode value)
        {
#if VITAKIT_CURSOR_UNLOCK_WINDOWED
            Cursor.lockState = Windowed ? CursorLockMode.None : value;
#else
            if (LeaveCursor) return;
            Cursor.lockState = value;
#endif
        }

        public static void set_visible(bool value)
        {
            if (LeaveCursor) return;
            Cursor.visible = value;
        }

        public static void SetResolution(int width, int height, FullScreenMode mode)
        {
            if (Fixed) return;
            if (Windowed) Screen.SetResolution(WindowWidth, WindowHeight, FullScreenMode.Windowed);
            else Screen.SetResolution(width, height, mode);
        }
    }
}
