package top.undefinedux.stella;
import android.os.ParcelFileDescriptor;

interface IGameFiles {
    void destroy() = 16777114;
    void checkIdle() = 1;
    boolean exists(String path) = 2;
    ParcelFileDescriptor open(String path, boolean staged) = 3;
    void publish(String path) = 4;
    void remove(String path) = 5;
}
