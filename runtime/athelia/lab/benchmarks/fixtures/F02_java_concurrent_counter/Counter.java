public class Counter {
    private int count = 0;
    private int resets = 0;

    public void increment() {
        count++;
    }

    public int get() {
        return count;
    }

    public void reset() {
        count = 0;
        resets++;
    }

    public int resetCount() {
        return resets;
    }
}
