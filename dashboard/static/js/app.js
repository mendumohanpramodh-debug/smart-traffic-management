console.log('dashboard loaded');

let chart = null;

function initChart() {
    const ctx = document.getElementById('densityChart').getContext('2d');
    chart = new Chart(ctx, {
        type: 'bar',
        data: {
            labels: ['North', 'East', 'South', 'West'],
            datasets: [{
                label: 'Vehicles per Lane',
                data: [0, 0, 0, 0],
                backgroundColor: '#3498db'
            }]
        },
        options: {
            responsive: true,
            scales: { y: { beginAtZero: true } }
        }
    });
}

async function updateDashboard() {
    try {
        const statsRes = await fetch('/api/stats');
        const stats = await statsRes.json();
        
        document.getElementById('vehicles_total').innerText = stats.vehicles_total || 0;
        document.getElementById('signal').innerText = stats.signal || '-';
        
        // Update chart
        if (chart && stats.lane_counts) {
            chart.data.datasets[0].data = [
                stats.lane_counts['north'] || 0,
                stats.lane_counts['east'] || 0,
                stats.lane_counts['south'] || 0,
                stats.lane_counts['west'] || 0
            ];
            chart.update();
        }

        const vioRes = await fetch('/api/violations');
        const violations = await vioRes.json();
        
        document.getElementById('v_helmet').innerText = violations.helmet || 0;
        document.getElementById('v_red').innerText = violations.red_light || 0;
        
        // Show unavailable status for emergency
        const emgElem = document.getElementById('v_emg');
        if (violations.emergency_status === 'unavailable_v1') {
            emgElem.innerText = "Not available in this version";
            emgElem.style.fontSize = "12px";
            emgElem.style.color = "#777";
        } else {
            emgElem.innerText = violations.emergency || 0;
        }
        
    } catch (err) {
        console.error("Error updating dashboard:", err);
    }
}

document.addEventListener('DOMContentLoaded', () => {
    initChart();
    setInterval(updateDashboard, 1000); // refresh every 1 second
});