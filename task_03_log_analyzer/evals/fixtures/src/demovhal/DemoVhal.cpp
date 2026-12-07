#define LOG_TAG "DemoVhal"
#include <log/log.h>
#include <android-base/logging.h>

int DemoVhal::get(int prop) {
    if (!mReady) {
        ALOGE("get(%d) called before init", prop);
        return -1;
    }
    ALOGV("get %d", prop);
    return 0;
}

void DemoVhal::init() {
    LOG(INFO) << "DemoVhal init, " << mProps.size() << " properties";
}
