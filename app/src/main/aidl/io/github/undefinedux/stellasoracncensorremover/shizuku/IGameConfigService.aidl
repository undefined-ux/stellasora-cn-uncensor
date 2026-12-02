package io.github.undefinedux.stellasoracncensorremover.shizuku;

interface IGameConfigService {
    void destroy() = 16777114;
    boolean fileExists(String path) = 1;
    String readText(String path) = 2;
    String writeText(String path, String content) = 3;
    String deleteFile(String path) = 4;
}
