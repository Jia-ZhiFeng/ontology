import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;

/** Starts the official server and requests its normal JVM shutdown on stop. */
public final class Neo4jWindowsMain {
    public static void main(String[] arguments) {
        if (arguments.length < 2) {
            throw new IllegalArgumentException("A stop file and Neo4j arguments are required");
        }
        Path stopFile = Path.of(arguments[0]);
        Thread watcher = new Thread(() -> {
            try {
                while (!Files.exists(stopFile)) {
                    Thread.sleep(250);
                }
                // Runs Neo4j's registered shutdown hooks, including store flush.
                System.exit(0);
            } catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
            }
        }, "ontology-stop-watcher");
        watcher.setDaemon(true);
        watcher.start();
        org.neo4j.server.CommunityEntryPoint.main(Arrays.copyOfRange(arguments, 1, arguments.length));
    }
}
