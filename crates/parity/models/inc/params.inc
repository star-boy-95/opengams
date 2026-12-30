* parameters shared by several programs
Parameter elas(i) 'elasticities %1' / food 0.6, energy 0.3, other 1.4 /;
$if set scale Scalar scale /%scale%/;
$if not set scale Scalar scale /1/;
