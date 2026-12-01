/* KitTrophy: a PS Vita native plugin (PRX) wrapping Sony's SceNpTrophy and SceNpTrophySetupDialog APIs.
   Unity 2018.2's PS Vita player has no managed trophy API; compat/Trophies.cs calls these exports through
   [DllImport("KitTrophy")].

   Flow on the PS Vita (there is no sceNpTrophyRegisterContext on PSP2):
     1. KitTrophyInit(commId) loads SCE_SYSMODULE_NP and SCE_SYSMODULE_NP_TROPHY, initialises NP and NP Trophy,
        creates the trophy context with a zeroed 160-byte signature (retail firmware needs NoTrpDrm to skip the
        NP comm-signature and TRP signature checks; Vita3K accepts unsigned packs directly), and starts
        SceNpTrophySetupDialog.
     2. KitTrophyPollSetup() is called once per frame while Unity's player drives sceCommonDialogUpdate:
        returns 1 while running, 0 when finished and ready, or a negative SCE error code on failure.
     3. KitTrophyUnlockedMask(mask4) fills four 32-bit words (128 bits, bit id&31 in mask4[id>>5]).
     4. KitTrophyUnlock(id) runs on a background thread: creates a handle, calls sceNpTrophyUnlockTrophy, destroys
        the handle; SCE_NP_TROPHY_ERROR_TROPHY_ALREADY_UNLOCKED (0x8055160f) counts as success (0).
     5. KitTrophyTerm() tears down the context and any modules this plugin loaded. */
#include <kernel.h>
#include <libsysmodule.h>
#include <moduleinfo.h>
#include <np.h>
#include <np_trophy_setup_dialog.h>

SCE_MODULE_INFO(KitTrophy, SCE_MODULE_ATTR_NONE, 1, 1);

#define PRX_EXPORT __declspec(dllexport)
#define MAX_INFLIGHT 4

static SceKernelLwMutexWork s_mutex;
static int s_mutex_inited = 0;

static SceNpTrophyContext s_context = SCE_NP_TROPHY_INVALID_CONTEXT;
static int s_loaded_np = 0;
static int s_loaded_trophy = 0;
static int s_np_inited = 0;
static int s_trophy_inited = 0;
static int s_setup_active = 0;
static int s_ready = 0;
static int s_stopping = 0;
static int s_inflight_count = 0;
static SceNpTrophyHandle s_inflight_handles[MAX_INFLIGHT];

static void lock_state(void)
{
	if (s_mutex_inited)
		sceKernelLockLwMutex(&s_mutex, 1, NULL);
}

static void unlock_state(void)
{
	if (s_mutex_inited)
		sceKernelUnlockLwMutex(&s_mutex, 1);
}

/* Tears down trophy state. Must be called with s_mutex held; returns 1 when teardown completed
   or 0 when a running setup dialog or in-flight call forced skipping context/module teardown. */
static int reset_state_locked(void)
{
	int i, waited;

	/* Clear s_ready first so no new unlock/mask calls can enter while tearing down. */
	s_ready = 0;
	s_stopping = 1;

	/* Abort any in-flight handle under the lock (before the worker can unregister/destroy it). */
	for (i = 0; i < MAX_INFLIGHT; i++) {
		if (s_inflight_handles[i] != SCE_NP_TROPHY_INVALID_HANDLE)
			sceNpTrophyAbortHandle(s_inflight_handles[i]);
	}

	/* Wait for in-flight calls to exit before destroying the context or unloading modules. */
	for (waited = 0; s_inflight_count > 0 && waited < 500; waited++) {
		unlock_state();
		sceKernelDelayThread(10000);
		lock_state();
	}
	if (s_inflight_count > 0)
		return 0;

	/* Only Term the setup dialog once its status is FINISHED; Abort is asynchronous. */
	if (s_setup_active) {
		SceCommonDialogStatus status = sceNpTrophySetupDialogGetStatus();
		if (status == SCE_COMMON_DIALOG_STATUS_RUNNING) {
			sceNpTrophySetupDialogAbort();
			for (waited = 0; waited < 20; waited++) {
				status = sceNpTrophySetupDialogGetStatus();
				if (status != SCE_COMMON_DIALOG_STATUS_RUNNING)
					break;
				unlock_state();
				sceKernelDelayThread(10000);
				lock_state();
			}
			status = sceNpTrophySetupDialogGetStatus();
		}
		if (status == SCE_COMMON_DIALOG_STATUS_FINISHED) {
			sceNpTrophySetupDialogTerm();
			s_setup_active = 0;
		} else if (status == SCE_COMMON_DIALOG_STATUS_NONE) {
			s_setup_active = 0;
		} else {
			/* Still running at shutdown: do not Term, destroy context, or unload modules under it. */
			return 0;
		}
	}

	if (s_context != SCE_NP_TROPHY_INVALID_CONTEXT) {
		sceNpTrophyDestroyContext(s_context);
		s_context = SCE_NP_TROPHY_INVALID_CONTEXT;
	}
	if (s_trophy_inited) {
		sceNpTrophyTerm();
		s_trophy_inited = 0;
	}
	if (s_np_inited) {
		sceNpTerm();
		s_np_inited = 0;
	}
	if (s_loaded_trophy) {
		sceSysmoduleUnloadModule(SCE_SYSMODULE_NP_TROPHY);
		s_loaded_trophy = 0;
	}
	if (s_loaded_np) {
		sceSysmoduleUnloadModule(SCE_SYSMODULE_NP);
		s_loaded_np = 0;
	}
	s_stopping = 0;
	return 1;
}

static int begin_call(SceNpTrophyContext *out_ctx)
{
	int ret = 0;
	lock_state();
	if (!s_ready || s_stopping || s_context == SCE_NP_TROPHY_INVALID_CONTEXT) {
		ret = (int)SCE_NP_TROPHY_ERROR_NOT_INITIALIZED;
	} else if (s_inflight_count >= MAX_INFLIGHT) {
		ret = (int)SCE_NP_TROPHY_ERROR_EXCEEDS_MAX;
	} else {
		*out_ctx = s_context;
		s_inflight_count++;
	}
	unlock_state();
	return ret;
}

static int register_handle(SceNpTrophyHandle handle)
{
	int i, slot = -1;
	lock_state();
	if (s_ready && !s_stopping) {
		for (i = 0; i < MAX_INFLIGHT; i++) {
			if (s_inflight_handles[i] == SCE_NP_TROPHY_INVALID_HANDLE) {
				s_inflight_handles[i] = handle;
				slot = i;
				break;
			}
		}
	}
	unlock_state();
	return slot;
}

static void unregister_handle(int slot)
{
	if (slot < 0 || slot >= MAX_INFLIGHT)
		return;
	lock_state();
	s_inflight_handles[slot] = SCE_NP_TROPHY_INVALID_HANDLE;
	unlock_state();
}

static void end_call(void)
{
	lock_state();
	if (s_inflight_count > 0)
		s_inflight_count--;
	unlock_state();
}

static int parse_comm_id(const char *str, SceNpCommunicationId *out)
{
	int i;
	if (!str || !out)
		return 0;
	for (i = 0; i < 9; i++) {
		char c = str[i];
		if (!((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')))
			return 0;
	}
	if (str[9] != '_')
		return 0;
	if (str[10] < '0' || str[10] > '9' || str[11] < '0' || str[11] > '9')
		return 0;
	if (str[12] != '\0')
		return 0;

	sceClibMemset(out, 0, sizeof(*out));
	sceClibMemcpy(out->data, str, 9);
	out->term = '\0';
	out->num = (SceUChar8)((str[10] - '0') * 10 + (str[11] - '0'));
	out->dummy = 0;
	return 1;
}

int module_start(SceSize size, const void *arg)
{
	int i;
	(void)size;
	(void)arg;
	for (i = 0; i < MAX_INFLIGHT; i++)
		s_inflight_handles[i] = SCE_NP_TROPHY_INVALID_HANDLE;
	if (!s_mutex_inited) {
		if (sceKernelCreateLwMutex(&s_mutex, "KitTrophy", SCE_KERNEL_LW_MUTEX_ATTR_TH_FIFO, 0, NULL) == 0)
			s_mutex_inited = 1;
	}
	return SCE_KERNEL_START_SUCCESS;
}

int module_stop(SceSize size, const void *arg)
{
	int complete;
	(void)size;
	(void)arg;
	lock_state();
	complete = reset_state_locked();
	unlock_state();
	if (complete && s_mutex_inited) {
		sceKernelDeleteLwMutex(&s_mutex);
		s_mutex_inited = 0;
	}
	return SCE_KERNEL_STOP_SUCCESS;
}

/* Initialises NP Trophy and starts the setup dialog. Returns 0 on success or an SCE error code (< 0). */
PRX_EXPORT int KitTrophyInit(const char *commId)
{
	SceNpCommunicationId id;
	SceNpCommunicationSignature sig;
	SceNpTrophySetupDialogParam param;
	int ret;

	lock_state();
	if (s_stopping) {
		unlock_state();
		return (int)SCE_NP_TROPHY_ERROR_NOT_INITIALIZED;
	}
	if (s_ready || s_setup_active) {
		unlock_state();
		return 0;
	}

	if (!parse_comm_id(commId, &id)) {
		unlock_state();
		return (int)SCE_NP_TROPHY_ERROR_INVALID_NPCOMMID;
	}

	if (sceSysmoduleIsLoaded(SCE_SYSMODULE_NP) != SCE_SYSMODULE_LOADED) {
		ret = sceSysmoduleLoadModule(SCE_SYSMODULE_NP);
		if (ret < 0) {
			unlock_state();
			return ret;
		}
		s_loaded_np = 1;
	}
	if (sceSysmoduleIsLoaded(SCE_SYSMODULE_NP_TROPHY) != SCE_SYSMODULE_LOADED) {
		ret = sceSysmoduleLoadModule(SCE_SYSMODULE_NP_TROPHY);
		if (ret < 0) {
			reset_state_locked();
			unlock_state();
			return ret;
		}
		s_loaded_trophy = 1;
	}

	ret = sceNpInit(NULL, NULL);
	if (ret == 0) {
		s_np_inited = 1;
	} else if (ret != (int)SCE_NP_ERROR_ALREADY_INITIALIZED) {
		reset_state_locked();
		unlock_state();
		return ret;
	}

	ret = sceNpTrophyInit(NULL);
	if (ret == 0) {
		s_trophy_inited = 1;
	} else if (ret != (int)SCE_NP_TROPHY_ERROR_ALREADY_INITIALIZED) {
		reset_state_locked();
		unlock_state();
		return ret;
	}

	sceClibMemset(&sig, 0, sizeof(sig));
	ret = sceNpTrophyCreateContext(&s_context, &id, &sig, 0);
	if (ret < 0) {
		s_context = SCE_NP_TROPHY_INVALID_CONTEXT;
		reset_state_locked();
		unlock_state();
		return ret;
	}

	sceNpTrophySetupDialogParamInit(&param);
	param.context = s_context;
	param.options = 0;
	ret = sceNpTrophySetupDialogInit(&param);
	if (ret < 0) {
		reset_state_locked();
		unlock_state();
		return ret;
	}
	s_setup_active = 1;
	unlock_state();
	return 0;
}

/* Polls the trophy setup dialog. Returns 1 while running, 0 when ready, or a negative SCE error code on failure. */
PRX_EXPORT int KitTrophyPollSetup(void)
{
	SceCommonDialogStatus status;
	SceNpTrophySetupDialogResult result;
	int ret, term_ret;

	lock_state();
	if (s_ready) {
		unlock_state();
		return 0;
	}
	if (!s_setup_active || s_stopping) {
		unlock_state();
		return (int)SCE_NP_TROPHY_ERROR_NOT_INITIALIZED;
	}

	status = sceNpTrophySetupDialogGetStatus();
	if (status != SCE_COMMON_DIALOG_STATUS_FINISHED) {
		unlock_state();
		return 1;
	}

	sceClibMemset(&result, 0, sizeof(result));
	ret = sceNpTrophySetupDialogGetResult(&result);
	term_ret = sceNpTrophySetupDialogTerm();
	s_setup_active = 0;

	if (ret < 0) {
		reset_state_locked();
		unlock_state();
		return ret;
	}
	if (term_ret < 0) {
		reset_state_locked();
		unlock_state();
		return term_ret;
	}
	if (result.result < 0) {
		reset_state_locked();
		unlock_state();
		return result.result;
	}
	if (result.result != SCE_COMMON_DIALOG_RESULT_OK) {
		reset_state_locked();
		unlock_state();
		return (int)SCE_NP_TROPHY_ERROR_UNKNOWN;
	}

	s_ready = 1;
	unlock_state();
	return 0;
}

/* Reads the 128-bit unlocked trophy bitmask into mask4[4]. Returns 0 on success or an SCE error code (< 0). */
PRX_EXPORT int KitTrophyUnlockedMask(unsigned int *mask4)
{
	SceNpTrophyContext ctx;
	SceNpTrophyHandle handle = SCE_NP_TROPHY_INVALID_HANDLE;
	SceNpTrophyFlagArray flags;
	SceUInt32 count = 0;
	int ret, slot, i;

	if (!mask4)
		return (int)SCE_NP_TROPHY_ERROR_INVALID_ARGUMENT;

	ret = begin_call(&ctx);
	if (ret < 0)
		return ret;

	ret = sceNpTrophyCreateHandle(&handle);
	if (ret < 0) {
		end_call();
		return ret;
	}

	slot = register_handle(handle);
	if (slot < 0) {
		sceNpTrophyDestroyHandle(handle);
		end_call();
		return (int)SCE_NP_TROPHY_ERROR_ABORT;
	}

	SCE_NP_TROPHY_FLAG_ZERO(&flags);
	ret = sceNpTrophyGetTrophyUnlockState(ctx, handle, &flags, &count);
	unregister_handle(slot);
	sceNpTrophyDestroyHandle(handle);
	end_call();
	if (ret < 0)
		return ret;

	for (i = 0; i < 4; i++)
		mask4[i] = flags.flagBits[i];
	return 0;
}

/* Unlocks trophy `id` (blocking; call from a background thread). ALREADY_UNLOCKED counts as 0. */
PRX_EXPORT int KitTrophyUnlock(int id)
{
	SceNpTrophyContext ctx;
	SceNpTrophyHandle handle = SCE_NP_TROPHY_INVALID_HANDLE;
	SceNpTrophyId plat_id = SCE_NP_TROPHY_INVALID_TROPHY_ID;
	int ret, slot;

	if (id < 0 || id >= SCE_NP_TROPHY_NUM_MAX)
		return (int)SCE_NP_TROPHY_ERROR_INVALID_TROPHY_ID;

	ret = begin_call(&ctx);
	if (ret < 0)
		return ret;

	ret = sceNpTrophyCreateHandle(&handle);
	if (ret < 0) {
		end_call();
		return ret;
	}

	slot = register_handle(handle);
	if (slot < 0) {
		sceNpTrophyDestroyHandle(handle);
		end_call();
		return (int)SCE_NP_TROPHY_ERROR_ABORT;
	}

	ret = sceNpTrophyUnlockTrophy(ctx, handle, (SceNpTrophyId)id, &plat_id);
	unregister_handle(slot);
	sceNpTrophyDestroyHandle(handle);
	end_call();

	if (ret == (int)SCE_NP_TROPHY_ERROR_TROPHY_ALREADY_UNLOCKED)
		return 0;
	return ret;
}

/* Tears down the trophy context and any sysmodules loaded by KitTrophyInit. */
PRX_EXPORT int KitTrophyTerm(void)
{
	lock_state();
	reset_state_locked();
	unlock_state();
	return 0;
}
