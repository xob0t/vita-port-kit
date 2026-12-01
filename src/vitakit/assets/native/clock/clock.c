/* KitClock: a PS Vita native plugin (PRX) that sets the ARM, GPU and GPU crossbar clocks. The 2018.2 player's start
   applies the project's power mode (scePowerSetConfigurationMode, mode C), which puts the CPU at 333 MHz;
   compat/Clock.cs calls KitClockSetArm through [DllImport("KitClock")] to raise it again. The SDK's
   libScePower_stub has no clock functions; build.py makes a stub library for their NIDs. The thread functions
   (threads.c) are part of the same module. */
#include <kernel.h>
#include <moduleinfo.h>

SCE_MODULE_INFO(KitClock, SCE_MODULE_ATTR_NONE, 1, 1);

int scePowerSetArmClockFrequency(int mhz);
int scePowerGetArmClockFrequency(void);
int scePowerSetGpuClockFrequency(int mhz);
int scePowerGetGpuClockFrequency(void);
int scePowerGetBusClockFrequency(void);
int scePowerSetGpuXbarClockFrequency(int mhz);
int scePowerGetGpuXbarClockFrequency(void);

#define PRX_EXPORT __declspec(dllexport)

int module_start(SceSize size, const void *arg)
{
	(void)size;
	(void)arg;
	return SCE_KERNEL_START_SUCCESS;
}

int module_stop(SceSize size, const void *arg)
{
	(void)size;
	(void)arg;
	return SCE_KERNEL_STOP_SUCCESS;
}

/* Returns the system's result (0 or an SCE error code). */
PRX_EXPORT int KitClockSetArm(int mhz)
{
	return scePowerSetArmClockFrequency(mhz);
}

/* The ARM clock in MHz. */
PRX_EXPORT int KitClockGetArm(void)
{
	return scePowerGetArmClockFrequency();
}

/* The GPU core clock: 41, 55, 111, 166 or 222 MHz (compat/Clock.cs). Returns the system's result. */
PRX_EXPORT int KitClockSetGpu(int mhz)
{
	return scePowerSetGpuClockFrequency(mhz);
}

/* The GPU core clock in MHz. */
PRX_EXPORT int KitClockGetGpu(void)
{
	return scePowerGetGpuClockFrequency();
}

/* The bus clock in MHz (the memory bus; only logged: an application's set returns 0 and changes nothing). */
PRX_EXPORT int KitClockGetBus(void)
{
	return scePowerGetBusClockFrequency();
}

/* The GPU crossbar clock (111 or 166 MHz). Returns the system's result. */
PRX_EXPORT int KitClockSetXbar(int mhz)
{
	return scePowerSetGpuXbarClockFrequency(mhz);
}

/* The GPU crossbar clock in MHz. */
PRX_EXPORT int KitClockGetXbar(void)
{
	return scePowerGetGpuXbarClockFrequency();
}

/* Ends the game's process (sceKernelExitProcess): for -kit-quit-after, when Application.Quit hasn't ended the
   player a few seconds later (a game's quit can leave it suspended, and the next launch then only resumes it).
   Doesn't return (int: build.py registers the PRX_EXPORT int functions). */
PRX_EXPORT int KitExit(void)
{
	return sceKernelExitProcess(0);
}
